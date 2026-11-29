"""Create the local PostgreSQL 16 drill cluster used by every scenario.

The cluster is a throw-away lab: it lives under LAB_ROOT, uses trust auth on the
loopback interface, and enables WAL archiving so point-in-time recovery can be
drilled for real. Nothing here touches a production system.

Usage:
    set PGBIN=C:\pgsql16\bin
    set LAB_ROOT=E:\rollback_lab
    python scripts/lab_bootstrap.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.lib.lab import (  # noqa: E402
    CFG, log, psql, run, scalar, spawn_detached, wait_ready,
)


def archive_bat() -> str:
    """Batch copy helper for WAL archiving.

    Two Windows details matter here and both were verified the hard way:
    the batch text is assembled by concatenation (cmd's %p/%f tokens break
    %-formatting), and the paths keep their native backslashes because copy
    reports "The system cannot find the file specified" for an absolute
    forward-slash source. A quoting helper keeps the literal percent signs.
    """
    target = str(CFG.wal_archive).rstrip("\\")
    return (
        "@echo off\r\n"
        'copy /Y "%~1" "' + target + '\\%~2" >nul\r\n'
        "exit /b %ERRORLEVEL%\r\n"
    )


def restore_bat() -> str:
    """Batch copy helper for WAL replay (restore_command)."""
    source = str(CFG.wal_archive).rstrip("\\")
    return (
        "@echo off\r\n"
        'copy /Y "' + source + '\\%~1" "%~2" >nul\r\n'
        "exit /b %ERRORLEVEL%\r\n"
    )


def write_wrappers() -> None:
    CFG.lab.mkdir(parents=True, exist_ok=True)
    CFG.wal_archive.mkdir(parents=True, exist_ok=True)
    CFG.backups.mkdir(parents=True, exist_ok=True)
    (CFG.lab / "archive.bat").write_text(archive_bat(), encoding="ascii", newline="")
    (CFG.lab / "restore.bat").write_text(restore_bat(), encoding="ascii", newline="")
    log("archive wrapper -> " + str(CFG.lab / "archive.bat"))
    log("restore wrapper -> " + str(CFG.lab / "restore.bat"))


def init_cluster() -> None:
    if (CFG.primary_data / "PG_VERSION").exists():
        log("cluster already initialised at " + str(CFG.primary_data))
        return
    import shutil
    if CFG.primary_data.exists():
        shutil.rmtree(CFG.primary_data)
    run([CFG.exe("initdb"), "-D", str(CFG.primary_data), "-U", CFG.user,
         "--auth=trust", "-E", "UTF8", "--locale=C"], check=True)


def start_cluster() -> None:
    if (CFG.primary_data / "postmaster.pid").exists():
        try:
            wait_ready(CFG.port, timeout=5)
            log("primary already running")
            return
        except Exception:
            log("stale postmaster.pid; removing it before start")
            (CFG.primary_data / "postmaster.pid").unlink()
    logf = CFG.lab / "primary.log"
    # The server must not be a child of this process: the harness terminates the
    # whole process tree when the command exits, which would take the cluster
    # down as soon as the drill script finished. Spawning detached is what keeps
    # it up for the next phase.
    spawn_detached([CFG.exe("pg_ctl"), "-D", str(CFG.primary_data),
                    "-l", str(logf), "-w", "-t", "120", "start"])
    wait_ready(CFG.port)
    log("primary accepting connections on port %d" % CFG.port)


def configure() -> None:
    archive_cmd = str(CFG.lab / "archive.bat").replace(chr(92), "/") + " %p %f"
    restore_cmd = str(CFG.lab / "restore.bat").replace(chr(92), "/") + " %f %p"
    # Values that need a restart are applied first, then the cluster is
    # restarted once and every setting is read back. Trusting ALTER SYSTEM
    # without reading the value back is how a lab silently ends up with
    # archive_mode = off while the drill believes archiving is on.
    psql("postgres", "ALTER SYSTEM SET wal_level = 'replica'")
    psql("postgres", "ALTER SYSTEM SET archive_mode = 'on'")
    psql("postgres", "ALTER SYSTEM SET archive_command = '" + archive_cmd + "'")
    psql("postgres", "ALTER SYSTEM SET restore_command = '" + restore_cmd + "'")
    psql("postgres", "ALTER SYSTEM SET archive_timeout = '30s'")
    psql("postgres", "ALTER SYSTEM SET max_wal_senders = 10")
    psql("postgres", "ALTER SYSTEM SET wal_keep_size = '512MB'")
    psql("postgres", "ALTER SYSTEM SET full_page_writes = 'on'")
    psql("postgres", "ALTER SYSTEM SET log_min_duration_statement = '1000ms'")
    psql("postgres", "SELECT pg_reload_conf()")

    # archive_mode is postmaster-level: restart and prove the values took.
    def _restart() -> None:
        run([CFG.exe("pg_ctl"), "-D", str(CFG.primary_data), "-m", "fast",
             "-w", "-t", "120", "stop"], check=False)
        deadline = time.time() + 30
        while (CFG.primary_data / "postmaster.pid").exists() and time.time() < deadline:
            time.sleep(0.5)
        spawn_detached([CFG.exe("pg_ctl"), "-D", str(CFG.primary_data), "-l",
                        str(CFG.lab / "primary.log"), "-w", "-t", "120", "start"])
        wait_ready(CFG.port)
    need_restart = scalar("postgres", "SELECT current_setting('archive_mode')") != "on"
    if need_restart:
        log("archive_mode needs a restart; restarting the cluster")
        _restart()
    for name, want in (("archive_mode", "on"), ("archive_timeout", "30s"),
                       ("wal_level", "replica"), ("max_wal_senders", "10")):
        got = scalar("postgres", "SELECT current_setting('" + name + "')")
        if got != want:
            raise RuntimeError("setting " + name + " is " + got + ", expected " + want)
        log("setting " + name + " = " + got + " (verified)")
    cmd = scalar("postgres", "SELECT current_setting('archive_command')")
    if archive_cmd not in cmd:
        raise RuntimeError("archive_command was not applied: " + cmd)
    log("archive_command = " + cmd + " (verified)")


def databases() -> None:
    for name in ("ms_platform", "ms_restore_check"):
        psql("postgres", "DROP DATABASE IF EXISTS " + name + " WITH (FORCE)")
        psql("postgres", "CREATE DATABASE " + name)
    log("databases ms_platform / ms_restore_check recreated")


def main() -> int:
    log("PGBIN       = " + str(CFG.pgbindir))
    log("LAB_ROOT    = " + str(CFG.lab))
    log("primary     = " + str(CFG.primary_data) + " (port " + str(CFG.port) + ")")
    log("restore     = " + str(CFG.restore_data) + " (port " + str(CFG.restore_port) + ")")
    log("wal archive = " + str(CFG.wal_archive))

    write_wrappers()
    init_cluster()
    start_cluster()
    configure()
    databases()

    rc, out = psql("postgres", "SELECT version(), current_setting('wal_level') AS wal_level", check=False)
    if rc != 0 or "replica" not in out:
        log("ERROR: cluster is not in archive mode")
        return 1

    psql("ms_platform", "SELECT pg_switch_wal() AS first_switch")
    deadline = time.time() + 60
    archived = 0
    while time.time() < deadline:
        archived = int(scalar("postgres",
                              "SELECT archived_count FROM pg_stat_archiver"))
        if archived > 0:
            break
        time.sleep(1)
    rc, out = psql("postgres",
                   "SELECT archived_count, failed_count, last_archived_wal "
                   "FROM pg_stat_archiver", check=False)
    log("archiver state:\n" + out)
    if archived == 0:
        log("ERROR: no WAL segment was archived; point-in-time recovery cannot work")
        return 1
    log("bootstrap complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())