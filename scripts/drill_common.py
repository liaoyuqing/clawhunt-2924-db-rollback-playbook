"""Shared plumbing for the three rollback drills.

Every drill runs against a throw-away PostgreSQL 16 cluster created by
scripts/lab_bootstrap.py. The drills never touch a production system: the
helpers below reset only the drill databases (not the cluster) so consecutive
scenarios stay fast and reproducible.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.lib.lab import (  # noqa: E402
    CFG, log, psql, run, scalar, stop_cluster,
)

REPO = Path(__file__).resolve().parents[1]
VERSIONS = REPO / "migrations" / "versions"
FIXTURES = REPO / "fixtures" / "migrations"


def _fixture_sets() -> dict[str, Path]:
    return {p.name: p for p in FIXTURES.iterdir() if p.is_dir()}


def fixtures_clear() -> None:
    """Remove every drill-only revision from the live migration directory."""
    for p in VERSIONS.glob("9*.py"):
        p.unlink()
        log("fixture revision removed: " + p.name)


def fixtures_enable(scenario: str) -> None:
    """Copy one scenario's drill-only revisions into the live directory."""
    fixtures_clear()
    src_dir = FIXTURES / scenario
    if not src_dir.exists():
        raise SystemExit("no fixture set named " + scenario)
    for src in sorted(src_dir.glob("*.py")):
        dst = VERSIONS / src.name
        dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
        log("fixture revision enabled: " + src.name)


def alembic_env() -> dict:
    env = dict(CFG.env)
    env["DATABASE_URL"] = (
        f"postgresql+psycopg://{CFG.user}@{CFG.host}:{CFG.port}/ms_platform"
    )
    return env


def alembic_run(*args: str) -> tuple[int, str]:
    return run([sys.executable, "-m", "alembic", *args], env=alembic_env(), check=False)


def upgrade(rev: str = "head") -> tuple[int, str]:
    return alembic_run("upgrade", rev)


def downgrade(rev: str) -> tuple[int, str]:
    return alembic_run("downgrade", rev)


def current_rev() -> str:
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "current"],
        env=alembic_env(), capture_output=True, text=True,
    )
    out = (proc.stdout + proc.stderr).strip()
    for line in out.splitlines():
        line = line.strip()
        if line and not line.startswith("INFO"):
            return line
    return "(none)"


def current_version_num() -> str:
    return scalar("ms_platform", "SELECT coalesce(max(version_num), '(none)') FROM alembic_version")


def ensure_lab() -> None:
    """Start the drill cluster, creating it on first use.

    A running cluster is not enough: point-in-time recovery is impossible unless
    WAL archiving is actually on, so the setting is read back and the bootstrap is
    re-run (which restarts the cluster) when it is not.
    """
    if (CFG.primary_data / "postmaster.pid").exists():
        try:
            scalar("postgres", "SELECT 1")
            archive_mode = scalar("postgres", "SELECT current_setting('archive_mode')")
            if archive_mode == "on":
                log("lab cluster already running on port " + str(CFG.port)
                    + " with archive_mode = on")
                return
            log("lab cluster is running with archive_mode = " + archive_mode
                + "; re-running the bootstrap to enable archiving")
        except Exception:
            log("stale postmaster.pid, restarting the lab cluster")
    run([sys.executable, str(REPO / "scripts" / "lab_bootstrap.py")], check=True,
        env={**CFG.env, "LAB_ROOT": str(CFG.lab)})


def reset_timeline_artifacts() -> None:
    """Clear archived WAL and the restored cluster before a drill.

    A previous drill promotes its restored copy, which forks a new timeline and
    leaves that timeline's history file plus its WAL segments in the shared
    archive. Every lockstep drill has to start from timeline 1 with an empty
    archive, otherwise the next PITR restore follows the abandoned timeline.
    """
    import shutil
    stop_cluster(CFG.restore_data, mode="immediate")
    if CFG.wal_archive.exists():
        shutil.rmtree(CFG.wal_archive)
    CFG.wal_archive.mkdir(parents=True, exist_ok=True)
    if CFG.restore_data.exists():
        shutil.rmtree(CFG.restore_data)
    log("WAL archive cleared and restored cluster removed")


def reset_databases() -> None:
    """Drop and recreate the drill databases, then apply the migration train."""
    log("### resetting the drill databases")
    for name in ("ms_platform", "ms_restore_check"):
        psql("postgres", "DROP DATABASE IF EXISTS " + name + " WITH (FORCE)")
        psql("postgres", "CREATE DATABASE " + name)
    rc, _ = upgrade("head")
    if rc != 0:
        raise RuntimeError("alembic upgrade head failed")


def fresh_lab(scenario: str | None = None) -> None:
    """Reset the databases to the shipped head, then enable a scenario's fixtures.

    The order matters: the drill-only revisions are copied in *after* the shipped
    train reaches its head, so the fixture can be applied as its own release.
    """
    fixtures_clear()
    ensure_lab()
    reset_timeline_artifacts()
    reset_databases()
    if scenario:
        fixtures_enable(scenario)


def psql_file(db: str, path: Path, variables: dict | None = None,
              check: bool = True, port: int | None = None) -> tuple[int, str]:
    """Run a .sql file, staged through an ASCII scratch path.

    psql echoes the failing script's path using the local ANSI code page, so a
    script living under a non-ASCII directory shows up as U+FFFD in the evidence
    log. Staging the identical bytes under LAB_ROOT keeps the message readable.
    """
    env = CFG.env.copy()
    if port:
        env["PGPORT"] = str(port)
    work = CFG.lab / "sql"
    work.mkdir(parents=True, exist_ok=True)
    staged = work / ("script_%d_%s" % (int(time.time() * 1000) % 1000000, path.name))
    staged.write_bytes(path.read_bytes())
    args = [CFG.exe("psql"), "-X", "-v", "ON_ERROR_STOP=1", "-d", db]
    for k, v in (variables or {}).items():
        args += ["-v", f"{k}={v}"]
    args += ["-f", str(staged)]
    return run(args, env=env, check=check)


def seed(name: str) -> None:
    psql_file("ms_platform", REPO / "scripts" / "seed" / name)


def q(db: str, sql: str, port: int | None = None) -> str:
    return scalar(db, sql, port=port)


def report(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    log("report -> " + str(path))


def budget(name: str, seconds: float, limit_s: float) -> dict:
    entry = {
        "phase": name,
        "seconds": round(seconds, 3),
        "budget_seconds": limit_s,
        "within_budget": seconds <= limit_s,
    }
    log("BUDGET %s: %.3fs <= %gs -> %s" % (name, seconds, limit_s,
                                           "PASS" if entry["within_budget"] else "FAIL"))
    return entry


def phase(name: str):
    class _P:
        def __enter__(self):
            self.t0 = time.perf_counter()
            log("=== " + name)
            return self

        def __exit__(self, *exc):
            self.seconds = time.perf_counter() - self.t0
            log("=== %s: %.3fs" % (name, self.seconds))
            return False
    return _P()