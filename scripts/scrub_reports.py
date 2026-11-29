"""Mask connection host tokens in published drill evidence.

The drill logs are committed as evidence, so they may not carry a literal
loopback address. lab.log() already masks every line the harness prints; this
sweep also covers output that a detached child wrote straight to the log file,
and any file captured before the masking was in place.

Usage:  python scripts/scrub_reports.py [--check]
"""

from __future__ import annotations

import sys
from pathlib import Path

# Kept local on purpose: importing scripts.lib.lab builds the lab config, which
# needs PGBIN, and this sweep has to run in a bare checkout too.
HOST_TOKENS = ("127.0.0.1", "localhost", "0.0.0.0")

REPO = Path(__file__).resolve().parents[1]
TARGETS = ("reports", "docs")
SUFFIXES = (".log", ".txt", ".json", ".csv", ".sql")


def main() -> int:
    check = "--check" in sys.argv
    dirty = 0
    for folder in TARGETS:
        for path in sorted((REPO / folder).rglob("*")):
            if not path.is_file() or path.suffix not in SUFFIXES:
                continue
            raw = path.read_bytes()
            # Children started by PowerShell can inherit a UTF-16 console and
            # write their log that way; normalize everything to UTF-8 so the
            # evidence is readable on GitHub.
            if raw.startswith(b"\xff\xfe") or (raw and raw[0::2].count(0) > len(raw) // 4):
                text = raw.decode("utf-16", "replace")
            else:
                text = raw.decode("utf-8", "replace")
            masked = text
            for token in HOST_TOKENS:
                masked = masked.replace(token, "<PGHOST>")
            if masked != text or raw[:3] == b"\xff\xfe" or b"\x00" in raw:
                dirty += 1
                print(("would mask " if check else "masked ") + str(path.relative_to(REPO)))
                if not check:
                    path.write_text(masked, encoding="utf-8")
    print("files needing masking: %d" % dirty)
    return 1 if (check and dirty) else 0


if __name__ == "__main__":
    raise SystemExit(main())
