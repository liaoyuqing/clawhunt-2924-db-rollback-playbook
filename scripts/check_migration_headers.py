"""Check every migration declares a usable rollback class.

The classification is what decides the recovery path, so it may not live in a
reviewer's memory: every revision carries a header field, and this check fails
when one is missing, unknown, or inconsistent with the code below it.

Rules enforced (docs/01-migration-classification.md):

  reversible   downgrade() must be implemented and must not raise.
  expand       downgrade() may exist; the preferred rollback is to keep the
               object and roll the application back, so a raising downgrade is
               allowed only with a reason in the note.
  destructive  downgrade() must raise, because an in-place downgrade would
               silently invent data that the migration removed.

Usage:
    python scripts/check_migration_headers.py
    python scripts/check_migration_headers.py --json docs/checks/classification.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

REPO = Path(__file__).resolve().parents[1]
VERSIONS = REPO / "migrations" / "versions"
CLASSES = ("reversible", "expand", "destructive")
FIELD = re.compile(r"^rollback-class:\s*(\S+)\s*$", re.MULTILINE)
OWNER = re.compile(r"^rollback-owner:\s*(\S+)\s*$", re.MULTILINE)
NOTE = re.compile(r"^rollback-note:\s*(.+?)(?=^\w[\w-]*:\s|\Z)", re.MULTILINE | re.DOTALL)
REVISION = re.compile(r"^revision\s*=\s*[\"']([^\"']+)[\"']", re.MULTILINE)
DOWNGRADE_RAISES = re.compile(r"def downgrade\(\)[^:]*:\s*(?:\"\"\"[\s\S]*?\"\"\"\s*)?raise\b")


def inspect_file(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    revision = REVISION.search(text)
    klass = FIELD.search(text)
    owner = OWNER.search(text)
    note = NOTE.search(text)
    has_downgrade = "def downgrade(" in text
    raises = bool(DOWNGRADE_RAISES.search(text))
    return {
        "file": path.name,
        "revision": revision.group(1) if revision else None,
        "rollback_class": klass.group(1) if klass else None,
        "rollback_owner": owner.group(1) if owner else None,
        "has_note": bool(note and note.group(1).strip()),
        "has_downgrade": has_downgrade,
        "downgrade_raises": raises,
    }


def problems_for(row: dict) -> list[str]:
    out = []
    if not row["revision"]:
        out.append("no module-level revision string")
    klass = row["rollback_class"]
    if klass is None:
        out.append("missing rollback-class header")
    elif klass not in CLASSES:
        out.append("unknown rollback-class " + str(klass))
    if not row["rollback_owner"]:
        out.append("missing rollback-owner header")
    if not row["has_note"]:
        out.append("missing rollback-note")
    if not row["has_downgrade"]:
        out.append("no downgrade() function")
    if klass == "reversible" and row["downgrade_raises"]:
        out.append("reversible revision has a downgrade() that raises")
    if klass == "destructive" and not row["downgrade_raises"]:
        out.append("destructive revision has a working downgrade(); it cannot "
                   "restore the removed data and must refuse instead")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default=None, help="also write the result as JSON")
    args = ap.parse_args()

    files = sorted(p for p in VERSIONS.glob("*.py") if p.name != "__init__.py")
    rows = []
    failed = 0
    print("revision                          class         owner         downgrade") 
    print("-" * 78)
    for path in files:
        row = inspect_file(path)
        issues = problems_for(row)
        row["problems"] = issues
        rows.append(row)
        if issues:
            failed += 1
        flag = "raises" if row["downgrade_raises"] else ("present" if row["has_downgrade"] else "absent")
        print("%-33s %-13s %-13s %-9s %s" % (
            (row["revision"] or path.stem)[:33],
            row["rollback_class"] or "(none)",
            (row["rollback_owner"] or "(none)")[:13],
            flag,
            "OK" if not issues else "PROBLEM"))
        for issue in issues:
            print("    - " + issue)

    counts = {k: sum(1 for r in rows if r["rollback_class"] == k) for k in CLASSES}
    print("")
    print("revisions: %d   reversible: %d   expand: %d   destructive: %d"
          % (len(rows), counts["reversible"], counts["expand"], counts["destructive"]))
    print("result: " + ("PASS" if failed == 0 else "FAIL (%d revision(s) need attention)" % failed))

    if args.json:
        out = Path(args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({
            "revisions": rows,
            "counts": counts,
            "failed": failed,
            "result": "PASS" if failed == 0 else "FAIL",
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print("json -> " + str(out))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
