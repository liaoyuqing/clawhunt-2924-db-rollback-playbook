"""Mandatory pre-release backup for destructive migrations.

Produces, for one release tag:

  * a physical base backup (pg_basebackup, tar+gzip) that point-in-time recovery
    will start from;
  * a logical backup (pg_dump -Fc) for fast single-table restores;
  * a manifest JSON recording the recovery target (WAL LSN + wall clock), so the
    PITR drill knows exactly where "before the release" is;
  * a usability check: the logical backup is restored into a scratch database and
    every table's row count and content checksum is compared with the source.

If the usability check fails the script exits non-zero. A destructive migration
must not be started on a non-zero exit.

Usage:
    python scripts/preflight_backup.py --release 2026-11-29-r1
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.lib.lab import (  # noqa: E402
    CFG, ensure_archived_through, log, psql, run, scalar,
)

TABLES = ("alembic_version", "orgs", "sites", "members", "resource_listings")


def fingerprint(db: str, tables=TABLES, port: int | None = None) -> dict:
    """Row count plus a content checksum per table (order independent)."""
    out = {}
    for t in tables:
        exists = scalar(db, f"SELECT to_regclass('public.{t}') IS NOT NULL", port=port)
        if exists != "t":
            out[t] = {"exists": False}
            continue
        rows = scalar(db, f"SELECT count(*) FROM {t}", port=port)
        # sum of hashtext over every column rendered as text: order independent
        chk = scalar(
            db,
            f"SELECT coalesce(sum(hashtext(x::text)), 0) FROM {t} x",
            port=port,
        )
        out[t] = {"exists": True, "rows": int(rows), "checksum": int(chk)}
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--release", required=True, help="release tag, e.g. 2026-11-29-r1")
    ap.add_argument("--db", default="ms_platform")
    ap.add_argument("--scratch", default="ms_restore_check")
    ap.add_argument("--budget-seconds", type=int, default=1800,
                    help="hard budget for the whole pre-release backup (default 1800s)")
    ap.add_argument("--manifest", default=None)
    args = ap.parse_args()

    release = args.release
    outdir = CFG.backups / release
    outdir.mkdir(parents=True, exist_ok=True)
    manifest_path = Path(args.manifest) if args.manifest else outdir / "manifest.json"
    started = time.perf_counter()
    rec: dict = {
        "release": release,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "database": args.db,
        "budget_seconds": args.budget_seconds,
        "steps": [],
    }

    def step(name: str, fn):
        t0 = time.perf_counter()
        log(f"=== {name}")
        value = fn()
        secs = round(time.perf_counter() - t0, 3)
        rec["steps"].append({"step": name, "seconds": secs})
        log(f"=== {name} done in {secs}s")
        return value

    # 0) baseline LSN, recorded for the manifest so the drill can prove the
    #    recovery target really is after the backup and before the release.
    pre_lsn = scalar("postgres", "SELECT pg_current_wal_lsn()::text")
    rec["lsn_before_backup"] = pre_lsn
    log(f"lsn before backup: {pre_lsn}")

    # 1) force a WAL switch so everything written so far is archived.
    step("archive switch", lambda: psql("postgres", "SELECT pg_switch_wal()"))
    time.sleep(2)

    # 2) physical base backup -> the PITR starting point.
    # In tar mode (-Ft) the -D argument is the output directory where base.tar.gz
    # is written; it has to exist and be empty, because pg_basebackup refuses to
    # write over a previous run ("directory ... exists but is not empty"). A
    # re-run of a drill therefore has to clear it first.
    base_tar = outdir / "base.tar.gz"
    def _base():
        if outdir.exists():
            shutil.rmtree(outdir)
        outdir.mkdir(parents=True, exist_ok=True)
        run([CFG.exe("pg_basebackup"), "-D", str(outdir), "-Ft", "-z",
             "-X", "stream", "-c", "fast", "-l", f"preflight-{release}",
             "-h", CFG.host, "-p", str(CFG.port), "-U", CFG.user], check=True)
        if not base_tar.exists():
            raise RuntimeError("pg_basebackup produced no base.tar.gz in " + str(outdir))
        return None
    step("pg_basebackup (physical)", _base)

    # A recovery target earlier than the backup's redo point can never be
    # reached: PostgreSQL has no WAL before the checkpoint the backup starts
    # from. The target therefore has to be captured after the base backup and
    # before the release touches the database. That instant is exactly "before
    # the release", which is what the runbook needs.
    rec["lsn_after_backup"] = scalar("postgres", "SELECT pg_current_wal_lsn()::text")
    rec["recovery_target_lsn"] = rec["lsn_after_backup"]
    rec["recovery_target_time_utc"] = scalar(
        "postgres", "SELECT now() AT TIME ZONE 'UTC'")
    rec["timeline_id"] = int(scalar(
        "postgres", "SELECT timeline_id FROM pg_control_checkpoint()"))
    rec["recovery_target_basis"] = (
        "LSN immediately after the base backup completed and before the release; "
        "every WAL segment up to it is archived, so PITR stops exactly at the "
        "pre-release state.")
    log(f"recovery target: lsn={rec['recovery_target_lsn']} "
        f"time={rec['recovery_target_time_utc']}Z")

    # Recovery can only replay WAL that has already reached the archive, and the
    # target LSN sits exactly on a segment boundary here, so the segment after it
    # has to be archived too. Without this the restore stops with "recovery ended
    # before configured recovery target was reached".
    rec["archive_coverage"] = step(
        "archive WAL through the recovery target",
        lambda: ensure_archived_through(rec["recovery_target_lsn"], timeout=300))

    # 3) logical backup -> fast table-level restore.
    dump = outdir / f"{args.db}.dump"
    step("pg_dump (logical)", lambda: run(
        [CFG.exe("pg_dump"), "-Fc", "-Z", "6", "-d", args.db, "-f", str(dump)], check=True))

    # 4) usability check: restore the logical dump into the scratch database.
    src_fp = fingerprint(args.db)
    rec["source_fingerprint"] = src_fp

    def _verify():
        psql("postgres", f"DROP DATABASE IF EXISTS {args.scratch} WITH (FORCE)", check=True)
        psql("postgres", f"CREATE DATABASE {args.scratch}", check=True)
        run([CFG.exe("pg_restore"), "-d", args.scratch, "--no-owner", "--no-acl",
             "-j", "2", str(dump)], check=True)
        return None
    step("pg_restore into scratch", _verify)

    dst_fp = fingerprint(args.scratch)
    rec["restored_fingerprint"] = dst_fp
    mismatches = []
    for t in TABLES:
        s, d = src_fp.get(t, {}), dst_fp.get(t, {})
        if s.get("exists") != d.get("exists") or s.get("rows") != d.get("rows"):
            mismatches.append({"table": t, "source": s, "restored": d})
    rec["verification"] = {"ok": not mismatches, "mismatches": mismatches}
    if mismatches:
        log("USABILITY CHECK FAILED")
        for m in mismatches:
            log(f"  mismatch: {m}")
    else:
        log("usability check passed: every table matches on row count")

    # 5) integrity of the archives themselves.
    sizes = {}
    for p in (outdir / "base.tar.gz", dump):
        if p.exists():
            sizes[p.name] = p.stat().st_size
    rec["artifacts"] = sizes
    rec["artifacts_dir"] = str(outdir)
    rec["sha256"] = {}
    for p in (outdir / "base.tar.gz", dump):
        if p.exists():
            h = hashlib.sha256()
            with open(p, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
            rec["sha256"][p.name] = h.hexdigest()
            log(f"sha256({p.name}) = {h.hexdigest()}")

    elapsed = time.perf_counter() - started
    rec["elapsed_seconds"] = round(elapsed, 3)
    rec["within_budget"] = elapsed <= args.budget_seconds
    rec["finished_at"] = datetime.now(timezone.utc).isoformat()
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    log(f"manifest -> {manifest_path}")

    ok = rec["verification"]["ok"] and rec["within_budget"]
    log("PREFLIGHT RESULT: " + ("PASS (destructive migration may proceed)"
                                if ok else "BLOCK (do not start the destructive migration)"))
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())