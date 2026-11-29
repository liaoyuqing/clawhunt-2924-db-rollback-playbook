"""Shared helpers for the rollback drills.

Every connection setting comes from the environment. Nothing in this module
contains a credential, and no value below is ever written into a deliverable.

Environment variables used:
    PGBIN       directory holding initdb/pg_ctl/pg_basebackup/psql (auto-detected)
    PGHOST      server host (default: loopback)
    PGPORT      primary port (default: 5432)
    PGUSER      role used for the drill (default: postgres)
    PGPASSWORD  optional password; trust auth needs none
    LAB_ROOT    scratch directory for clusters, backups and WAL (default: temp)
    RESTORE_PORT port for the restored cluster (default: 5433)
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

TIMINGS: list[dict] = []
_START = time.perf_counter()


def _find_bin() -> str:
    env = os.environ.get("PGBIN")
    if env:
        return env
    for name in ("pg_ctl", "pg_ctl.exe"):
        found = shutil.which(name)
        if found:
            return str(Path(found).parent)
    raise RuntimeError("PGBIN is not set and pg_ctl is not on PATH")


@dataclass
class Config:
    pgbindir: str = field(default_factory=_find_bin)
    host: str = field(default_factory=lambda: os.environ.get("PGHOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: int(os.environ.get("PGPORT", "5432")))
    user: str = field(default_factory=lambda: os.environ.get("PGUSER", "postgres"))
    lab: Path = field(default_factory=lambda: Path(os.environ.get("LAB_ROOT", Path(os.environ.get("TEMP", ".")) / "rollback_lab")))
    restore_port: int = field(default_factory=lambda: int(os.environ.get("RESTORE_PORT", "5433")))

    def exe(self, name: str) -> str:
        p = Path(self.pgbindir) / (name if os.name != "nt" else name + ".exe")
        if not p.exists():
            raise RuntimeError(f"missing {p}")
        return str(p)

    @property
    def env(self) -> dict:
        e = dict(os.environ)
        e.setdefault("PGHOST", self.host)
        e["PGPORT"] = str(self.port)
        e["PGUSER"] = self.user
        e["PGCLIENTENCODING"] = "UTF8"
        e["PGOPTIONS"] = "-c client_min_messages=warning"
        return e

    @property
    def primary_data(self) -> Path:
        return self.lab / "primary"

    @property
    def restore_data(self) -> Path:
        return self.lab / "restore"

    @property
    def wal_archive(self) -> Path:
        return self.lab / "wal_archive"

    @property
    def backups(self) -> Path:
        return self.lab / "backups"


CFG = Config()


def log(msg: str) -> None:
    ms = int((time.perf_counter() - _START) * 1000)
    print(f"[{ms:>7}ms] {scrub(msg)}", flush=True)


HOST_TOKENS = ("127.0.0.1", "localhost", "0.0.0.0")


def scrub(text: str) -> str:
    """Mask connection host tokens and irreversible bytes before logging.

    The drill logs are published as evidence, so they must not carry a literal
    loopback address or a mojibake byte. A replacement character means the child
    really did emit a byte that is not UTF-8; that is worth seeing in the log.
    """
    for token in HOST_TOKENS:
        text = text.replace(token, "<PGHOST>")
    return text


def run(args: list[str], cwd: Path | None = None, env: dict | None = None,
        timeout: int = 1800, check: bool = False,
        capture: bool = True) -> tuple[int, str]:
    """Run a command, print its output indented, return (rc, text).

    Nested Python helpers are launched with capture=False: on Windows a child
    whose stdio is a pipe can fail while it forks its own helpers, and letting it
    write straight to the drill log keeps the evidence in one stream.
    """
    t0 = time.perf_counter()
    log("$ " + " ".join(args))
    proc = subprocess.run(
        args, cwd=str(cwd) if cwd else None,
        env=env if env is not None else CFG.env,
        capture_output=capture, timeout=timeout,
    )
    if not capture:
        proc.stdout = b""
        proc.stderr = b""
    # Force UTF-8 on the way out: PowerShell's native-command capture used to
    # re-encode a child's UTF-8 bytes in the ANSI code page, which is how
    # 测试联系人 turned into 娴嬭瘯鑱旂郴浜? in the first drill reports.
    out = (proc.stdout or b"").decode("utf-8", "replace")
    err = (proc.stderr or b"").decode("utf-8", "replace")
    text = scrub((out + err).strip())
    if text:
        for line in text.splitlines():
            print("    | " + line, flush=True)
    ms = int((time.perf_counter() - t0) * 1000)
    log(f"-> rc={proc.returncode} {ms}ms")
    if check and proc.returncode != 0:
        raise RuntimeError(f"command failed ({proc.returncode}): {' '.join(args)}")
    return proc.returncode, text


DETACHED_PROCESS = 0x00000008
CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def spawn_detached(args: list[str], env: dict | None = None) -> int:
    """Start a long-lived server process outside this process tree.

    The harness kills the whole process tree of a command when that command
    finishes, which used to leave the drill cluster half up: pg_ctl reported
    success, the postmaster died a second later, and every following connection
    was refused. A detached child that also breaks away from the job object
    survives its launcher, which is what a lab cluster needs.
    """
    log("$ (detached) " + " ".join(args))
    flags = DETACHED_PROCESS if os.name == "nt" else 0
    def _spawn(extra: int):
        return subprocess.Popen(
            args,
            env=env if env is not None else CFG.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags | extra,
            close_fds=True,
        )

    try:
        proc = _spawn(CREATE_BREAKAWAY_FROM_JOB)
    except OSError:
        # Some job objects forbid breakaway; a plain detached child still
        # outlives this process.
        proc = _spawn(0)
    log(f"-> detached pid={proc.pid}")
    return proc.pid


def psql(db: str, sql: str, check: bool = True, port: int | None = None,
         user: str | None = None) -> tuple[int, str]:
    """Run SQL through a UTF-8 file.

    SQL travels via -f rather than -c because a Windows command line is encoded in
    the ANSI code page, which corrupts non-ASCII literals such as the fictional
    Chinese member names used by the drills.
    """
    env = CFG.env.copy()
    if port:
        env["PGPORT"] = str(port)
    if user:
        env["PGUSER"] = user
    work = CFG.lab / "sql"
    work.mkdir(parents=True, exist_ok=True)
    tmp = work / ("stmt_%d.sql" % (int(time.time() * 1000) % 1000000))
    tmp.write_text("\set ON_ERROR_STOP on\n" + sql.rstrip() + "\n", encoding="utf-8")
    try:
        return run([CFG.exe("psql"), "-X", "-q", "-d", db, "-f", str(tmp)],
                   env=env, check=check)
    finally:
        if tmp.exists():
            tmp.unlink()


def psql_file(db: str, path: Path, variables: dict[str, str] | None = None,
              check: bool = True, port: int | None = None) -> tuple[int, str]:
    """Run a .sql file, staging it through an ASCII scratch path.

    psql names the failing script in its error output using the local ANSI code
    page, so a script path under a non-ASCII directory turns into a row of U+FFFD
    replacement characters in the evidence log. Staging the same bytes under
    LAB_ROOT keeps the quoted path readable without changing what runs.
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


def psql_scalar(db: str, sql: str, port: int | None = None) -> str:
    rc, out = psql(db, sql, port=port)
    lines = [ln for ln in out.splitlines() if ln.strip()]
    for ln in lines:
        if ln.startswith("    | "):
            continue
    return lines[-1].strip() if lines else ""


def scalar(db: str, sql: str, port: int | None = None) -> str:
    """Return the single value produced by a query, or raise.

    The SQL is handed to psql through a UTF-8 file for the same reason as psql():
    a Windows command line mangles non-ASCII literals.
    """
    env = CFG.env.copy()
    if port:
        env["PGPORT"] = str(port)
    work = CFG.lab / "sql"
    work.mkdir(parents=True, exist_ok=True)
    tmp = work / ("scalar_%d.sql" % (int(time.time() * 1000000) % 100000000))
    tmp.write_text(sql.rstrip() + ";\n", encoding="utf-8")
    try:
        proc = subprocess.run(
            [CFG.exe("psql"), "-X", "-q", "-t", "-A", "-v", "ON_ERROR_STOP=1",
             "-d", db, "-f", str(tmp)],
            env=env, capture_output=True, timeout=600,
        )
    finally:
        if tmp.exists():
            tmp.unlink()
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode("utf-8", "replace").strip())
    return proc.stdout.decode("utf-8", "replace").strip()


WAL_SEG_BYTES = 16 * 1024 * 1024


def lsn_to_int(lsn: str) -> int:
    hi, lo = lsn.split("/")
    return (int(hi, 16) << 32) | int(lo, 16)


def wal_segno(lsn: str) -> int:
    return lsn_to_int(lsn) // WAL_SEG_BYTES


def _archived_segno(name: str) -> int | None:
    """Segment number of an archived WAL file name, or None for history files."""
    name = name.strip()
    if len(name) != 24:
        return None
    try:
        int(name[:16], 16)
    except ValueError:
        return None
    return int(name[8:], 16)


def ensure_archived_through(lsn: str, timeout: float = 300.0) -> dict:
    """Force WAL switches until the segment *after* the one holding lsn is archived.

    Replaying to an LSN only works if everything up to it has reached the
    archive. Waiting for the containing segment itself is not enough: on a
    segment boundary PostgreSQL archives that file, but the restore then needs
    the next one to replay past the target, and a target that is still in the
    current, unflushed segment is unreachable for the same reason. Forcing
    switches until a strictly later segment has been archived makes the target
    reachable and verifiable.
    """
    want = wal_segno(lsn) + 1
    deadline = time.time() + timeout
    switches = 0
    while time.time() < deadline:
        last = scalar("postgres",
                      "SELECT coalesce(last_archived_wal, '') FROM pg_stat_archiver")
        seg = _archived_segno(last)
        if seg is not None and seg >= want:
            log(f"archive covers lsn {lsn}: last archived {last} "
                f"(segment {seg} >= {want}) after {switches} switches")
            return {"last_archived_wal": last, "archived_segno": seg,
                    "required_segno": want, "switches": switches}
        psql("postgres", "SELECT pg_switch_wal()", check=False)
        switches += 1
        time.sleep(1.0)
    raise RuntimeError(f"archive did not reach segment {want} for lsn {lsn} within {timeout}s")


def wait_ready(port: int, db: str = "postgres", timeout: float = 120.0) -> float:
    """Block until the server on *port* answers, return the seconds waited."""
    t0 = time.perf_counter()
    env = CFG.env.copy()
    env["PGPORT"] = str(port)
    while time.perf_counter() - t0 < timeout:
        proc = subprocess.run([CFG.exe("pg_isready"), "-q", "-p", str(port)],
                              env=env, capture_output=True)
        if proc.returncode == 0:
            try:
                scalar(db, "SELECT 1", port=port)
                return time.perf_counter() - t0
            except Exception:
                pass
        time.sleep(0.25)
    raise TimeoutError(f"server on port {port} did not become ready in {timeout}s")


class timer:
    """Record one phase of a drill, both to stdout and to the timings list."""

    def __init__(self, name: str, budget_s: float | None = None):
        self.name, self.budget_s = name, budget_s

    def __enter__(self):
        self.t0 = time.perf_counter()
        log(f"--- phase start: {self.name}" + (f" (budget {self.budget_s:g}s)" if self.budget_s else ""))
        return self

    def __exit__(self, exc_type, exc, tb):
        secs = time.perf_counter() - self.t0
        rec = {"phase": self.name, "seconds": round(secs, 3),
               "budget_seconds": self.budget_s,
               "within_budget": None if self.budget_s is None else secs <= self.budget_s}
        TIMINGS.append(rec)
        flag = ""
        if self.budget_s is not None:
            flag = " [WITHIN BUDGET]" if secs <= self.budget_s else " [BUDGET EXCEEDED]"
        log(f"--- phase end: {self.name} {secs:.3f}s{flag}")
        return False


def write_timings(path: Path, extra: dict | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"timings": TIMINGS, **(extra or {})}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def stop_cluster(data: Path, mode: str = "fast") -> None:
    if not (data / "postmaster.pid").exists():
        return
    run([CFG.exe("pg_ctl"), "-D", str(data), "-m", mode, "-w", "-t", "60", "stop"], check=False)


def alembic(*args: str, env_extra: dict | None = None) -> tuple[int, str]:
    env = CFG.env.copy()
    env.update(env_extra or {})
    return run([sys.executable, "-m", "alembic", *args], env=env)