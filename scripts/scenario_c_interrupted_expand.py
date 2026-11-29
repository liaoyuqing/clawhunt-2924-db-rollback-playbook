"""Scenario C: an interrupted expand migration, transactional vs non-transactional.

Incident shape
  9001_drill_autocommit adds a column transactionally and then builds its index
  inside autocommit_block(), because CREATE INDEX CONCURRENTLY cannot run inside
  a transaction. A kill in the middle of that second block leaves the column
  present, the index missing and alembic_version still pointing at the previous
  revision - a half-applied release that the schema history does not describe.

  9001_drill_transactional is the same release written as one transaction. The
  same kill rolls everything back: no column, no index, and alembic_version
  untouched, so the retry is a plain re-run.

Runbook path (docs/03-scenarios.md, scenario C)
  1. kill the backend in the middle of both variants and compare what survives
  2. show that the transactional variant is a clean retry (idempotent re-run)
  3. show that the split variant needs the resume path: the stray column is part
     of the target schema, so the resume re-runs the same revision, guarded by
     IF NOT EXISTS, and the index is rebuilt until it is valid
  4. a resume must never trust a half-built index: pg_index.indisvalid is checked

Usage:  python scripts/scenario_c_interrupted_expand.py
"""

from __future__ import annotations

import json
import subprocess
import sys
import time as _time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.lib.lab import log, psql  # noqa: E402
from scripts.drill_common import (  # noqa: E402
    REPO,
    alembic_env,
    current_version_num,
    fresh_lab,
    phase,
    q,
    report,
    seed,
    upgrade,
)

OUT = REPO / "reports" / "scenario_c"
COLUMN = "match_score"
INDEX = "ix_members_match_score"


def column_present() -> bool:
    return q("ms_platform",
             "SELECT count(*) FROM information_schema.columns "
             "WHERE table_schema = 'public' AND table_name = 'members' "
             "AND column_name = '" + COLUMN + "'") == "1"


def index_state() -> dict:
    exists = q("ms_platform",
               "SELECT count(*) FROM pg_class c JOIN pg_namespace n "
               "ON n.oid = c.relnamespace WHERE n.nspname = 'public' "
               "AND c.relkind = 'i' AND c.relname = '" + INDEX + "'") == "1"
    valid = None
    if exists:
        valid = q("ms_platform",
                  "SELECT bool_and(indisvalid)::text FROM pg_index i "
                  "JOIN pg_class c ON c.oid = i.indexrelid "
                  "WHERE c.relname = '" + INDEX + "'")
    return {"exists": exists, "valid": valid}


def describe(label: str) -> dict:
    return {
        "label": label,
        "alembic_version": current_version_num(),
        "column_present": column_present(),
        "index": index_state(),
    }


def kill_mid_migration(revision: str, kill_after_s: float) -> dict:
    """Start an upgrade in the background and terminate its backend mid-flight.

    The backend is found by application_name (set through PGAPPNAME) instead of a
    guessed pid, so the kill provably hits the migration session.
    """
    env = alembic_env()
    env["PGAPPNAME"] = "drill_migration_" + revision
    t0 = _time.perf_counter()
    proc = subprocess.Popen(
        [sys.executable, "-m", "alembic", "upgrade", revision],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    killed = False
    pid = None
    detail = ""
    try:
        _time.sleep(kill_after_s)
        pid = q("postgres",
                "SELECT pid::text FROM pg_stat_activity "
                "WHERE application_name = 'drill_migration_" + revision + "' "
                "AND state <> 'idle' ORDER BY backend_start DESC LIMIT 1")
        if pid:
            rc, out = psql("postgres", "SELECT pg_terminate_backend(" + pid + ")",
                           check=False)
            killed = rc == 0
            detail = out.strip().splitlines()[-1] if out.strip() else ""
        else:
            detail = "no active migration backend found"
    finally:
        try:
            err = proc.communicate(timeout=180)[1] or b""
        except subprocess.TimeoutExpired:
            proc.kill()
            err = proc.communicate()[1] or b""
    elapsed = round(_time.perf_counter() - t0, 3)
    err_text = err.decode("utf-8", "replace")
    return {
        "revision": revision,
        "kill_after_seconds": kill_after_s,
        "backend_pid": pid,
        "killed": killed,
        "terminate_result": detail,
        "alembic_rc": proc.returncode,
        "elapsed_seconds": elapsed,
        "stderr_tail": [ln for ln in err_text.splitlines() if ln.strip()][-6:],
    }


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    rec = {
        "scenario": "C: interrupted expand migration",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "steps": [],
    }

    # ================= variant 1: the split (non-transactional) release.
    with phase("variant 1: build lab for the split release") as p:
        fresh_lab("scenario_c_autocommit")
        seed("seed_0005.sql")
    rec["steps"].append({"phase": "variant 1 setup", "seconds": round(p.seconds, 3)})
    before = describe("before the release")
    log("variant 1 before: " + json.dumps(before))

    with phase("variant 1: kill the migration backend mid-flight") as p:
        kill1 = kill_mid_migration("9001_drill_autocommit", kill_after_s=4.0)
    rec["steps"].append({"phase": "variant 1 kill", "seconds": round(p.seconds, 3)})
    after1 = describe("after the interruption")
    rec["variant_split"] = {
        "before": before,
        "kill": kill1,
        "after": after1,
        "half_applied": (after1["column_present"]
                         and after1["alembic_version"] == before["alembic_version"]),
        "index_never_built": not after1["index"]["exists"],
    }
    log("variant 1 after kill: " + json.dumps(after1))

    with phase("variant 1: resume by re-running the same revision") as p:
        rc_resume, out_resume = upgrade("9001_drill_autocommit")
        (OUT / "variant1_resume.log").write_text(out_resume, encoding="utf-8")
    rec["steps"].append({"phase": "variant 1 resume", "seconds": round(p.seconds, 3)})
    after1_resume = describe("after the resume")
    rec["variant_split"]["resume"] = {
        "rc": rc_resume,
        "state": after1_resume,
        "revision_now": current_version_num(),
        "index_valid_after_resume": after1_resume["index"]["valid"] == "true",
    }
    log("variant 1 after resume: " + json.dumps(after1_resume))

    # ================= variant 2: the same release as one transaction.
    with phase("variant 2: build lab for the transactional release") as p:
        fresh_lab("scenario_c_txn")
        seed("seed_0005.sql")
    rec["steps"].append({"phase": "variant 2 setup", "seconds": round(p.seconds, 3)})
    before2 = describe("variant 2 before the release")
    log("variant 2 before: " + json.dumps(before2))

    with phase("variant 2: kill the migration backend mid-flight") as p:
        kill2 = kill_mid_migration("9001_drill_transactional", kill_after_s=4.0)
    rec["steps"].append({"phase": "variant 2 kill", "seconds": round(p.seconds, 3)})
    after2 = describe("variant 2 after the interruption")
    rec["variant_transactional"] = {
        "before": before2,
        "kill": kill2,
        "after": after2,
        "fully_rolled_back": (not after2["column_present"]
                              and not after2["index"]["exists"]
                              and after2["alembic_version"] == before2["alembic_version"]),
    }
    log("variant 2 after kill: " + json.dumps(after2))

    with phase("variant 2: clean retry after the interruption") as p:
        rc_retry, out_retry = upgrade("9001_drill_transactional")
        (OUT / "variant2_retry.log").write_text(out_retry, encoding="utf-8")
    rec["steps"].append({"phase": "variant 2 retry", "seconds": round(p.seconds, 3)})
    after2_retry = describe("variant 2 after the retry")
    rec["variant_transactional"]["retry"] = {
        "rc": rc_retry,
        "state": after2_retry,
        "revision_now": current_version_num(),
    }
    log("variant 2 after retry: " + json.dumps(after2_retry))

    rec["recovery_ok"] = bool(
        rec["variant_split"]["half_applied"]
        and rec["variant_split"]["resume"]["rc"] == 0
        and rec["variant_split"]["resume"]["index_valid_after_resume"]
        and rec["variant_transactional"]["fully_rolled_back"]
        and rec["variant_transactional"]["retry"]["rc"] == 0
        and after2_retry["column_present"]
        and after2_retry["index"]["valid"] == "true"
        and after1_resume["column_present"]
    )
    rec["finished_at"] = datetime.now(timezone.utc).isoformat()
    rec["result"] = "PASS" if rec["recovery_ok"] else "FAIL"
    report(OUT / "scenario_c.json", rec)

    log("")
    log("SUMMARY scenario C")
    log("  split release: column survives kill   : "
        + str(rec["variant_split"]["half_applied"]))
    log("  split release: index never built      : "
        + str(rec["variant_split"]["index_never_built"]))
    log("  split release: resume rc              : %d"
        % rec["variant_split"]["resume"]["rc"])
    log("  split release: index valid after      : "
        + str(rec["variant_split"]["resume"]["index_valid_after_resume"]))
    log("  txn release: rolled back on kill      : "
        + str(rec["variant_transactional"]["fully_rolled_back"]))
    log("  txn release: retry rc                 : %d"
        % rec["variant_transactional"]["retry"]["rc"])
    log("  result                                : " + rec["result"])
    return 0 if rec["recovery_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
