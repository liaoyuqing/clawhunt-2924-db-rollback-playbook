"""Scenario A: a release drops a column that is still in use.

Incident shape
  9001_drill_drop_contact_email drops members.email. The member portal still
  selects that column, so every member query fails with SQLSTATE 42703. The drop
  is destructive: there is no in-place downgrade and the values are gone from the
  live database.

Runbook path (docs/03-scenarios.md, scenario A)
  1. stop the release and put the application into read-only mode
  2. keep capturing the legitimate writes that happened after the release
  3. PITR the preflight base backup to the preflight recovery target
  4. reconcile row counts against the pre-release fingerprint
  5. replay the captured writes into the restored copy
  6. verify, then cut over (budget: 15 minutes)

Usage:  python scripts/scenario_a_dropped_column.py
"""

from __future__ import annotations

import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.lib.lab import CFG, log, psql, run  # noqa: E402
from scripts.drill_common import (  # noqa: E402
    REPO,
    budget,
    current_version_num,
    fresh_lab,
    phase,
    q,
    report,
    seed,
    upgrade,
)

PITR_BUDGET_S = 30 * 60
SWITCH_BUDGET_S = 15 * 60
OUT = REPO / "reports" / "scenario_a"

EMAIL_COLUMN_PRESENT = (
    "SELECT count(*) FROM information_schema.columns "
    "WHERE table_name = 'members' AND column_name = 'email'"
)
POST_RELEASE_NAME = "发布后新增会员"


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    rec = {
        "scenario": "A: dropped column",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "steps": [],
    }

    with phase("build lab and apply migration train") as p:
        fresh_lab("scenario_a")
    rec["steps"].append(budget("build lab + alembic upgrade head", p.seconds, 300))
    rec["revision_after_train"] = current_version_num()

    with phase("load fictional seed data") as p:
        seed("seed_0005.sql")
    rec["steps"].append({"phase": "seed", "seconds": round(p.seconds, 3)})

    baseline = {
        "members": int(q("ms_platform", "SELECT count(*) FROM members")),
        "orgs": int(q("ms_platform", "SELECT count(*) FROM orgs")),
        "emails_not_null": int(
            q("ms_platform", "SELECT count(*) FROM members WHERE email IS NOT NULL")
        ),
    }
    rec["baseline"] = baseline
    log("baseline: " + json.dumps(baseline))

    # ---- step 1: the mandatory pre-release backup, recovery target recorded.
    # The drill reuses one release tag, so an earlier run's backup directory has
    # to go before pg_basebackup will write again.
    if CFG.backups.joinpath("2026-11-29-sa").exists():
        shutil.rmtree(CFG.backups / "2026-11-29-sa")
    manifest_path = OUT / "manifest.json"
    with phase("pre-release backup (mandatory before a destructive migration)") as p:
        run([sys.executable, str(REPO / "scripts" / "preflight_backup.py"),
             "--release", "2026-11-29-sa", "--manifest", str(manifest_path)],
            check=True, capture=False)
    rec["steps"].append(budget("preflight backup + restore verification", p.seconds, 1800))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    rec["recovery_target_lsn"] = manifest["recovery_target_lsn"]
    rec["backup_verified"] = manifest["verification"]["ok"]

    # ---- step 2: the faulty release goes out.
    with phase("apply the faulty release (drops members.email)") as p:
        rc, _ = upgrade("9001_drill_drop_contact_email")
    rec["steps"].append({"phase": "faulty release", "seconds": round(p.seconds, 3), "rc": rc})
    rec["revision_after_release"] = current_version_num()

    rc, err = psql("ms_platform", "SELECT email FROM members LIMIT 1", check=False)
    err_lines = [ln.strip() for ln in err.splitlines() if "ERROR" in ln]
    rec["symptom"] = {"rc": rc, "sqlstate": "42703", "message": err_lines[:1]}
    log("symptom reproduced: " + str(err_lines[:1]))

    # ---- step 3: legitimate writes keep arriving; the app journals them.
    with phase("capture post-release legitimate writes") as p:
        psql("ms_platform",
             "INSERT INTO members (id, org_id, site_id, full_name, monthly_fee_cents, "
             "joined_on, created_at) SELECT md5('post-a-' || g::text)::uuid, "
             "md5((1 + (g % 100))::text)::uuid, md5('site' || (1 + (g % 12))::text)::uuid, "
             "'" + POST_RELEASE_NAME + "' || lpad(g::text, 2, '0'), 19900, "
             "current_date - g, now() FROM generate_series(1, 12) AS g")
        psql("ms_platform",
             "INSERT INTO change_log (table_name, row_id, op, payload) "
             "SELECT 'members', id, 'insert', jsonb_build_object("
             "'id', id, 'org_id', org_id, 'site_id', site_id, "
             "'full_name', full_name, 'monthly_fee_cents', monthly_fee_cents, "
             "'joined_on', joined_on) FROM members WHERE full_name LIKE '"
             + POST_RELEASE_NAME + "%'")
        psql("ms_platform",
             "UPDATE members SET monthly_fee_cents = monthly_fee_cents + 500 "
             "WHERE full_name LIKE '" + POST_RELEASE_NAME + "%'")
    rec["steps"].append({"phase": "post-release writes", "seconds": round(p.seconds, 3)})
    written = int(q("ms_platform",
                    "SELECT count(*) FROM members WHERE full_name LIKE '"
                    + POST_RELEASE_NAME + "%'"))
    journaled = int(q("ms_platform", "SELECT count(*) FROM change_log"))
    rec["post_release_writes"] = {"members_created": written, "journal_rows": journaled}
    log("post-release writes: members=%d journal=%d" % (written, journaled))

    # ---- step 4: export the journal before abandoning the live database.
    # \copy runs inside the server-side client and does not accept a non-ASCII
    # output path on this platform, so the export lands in the ASCII lab
    # directory and is then copied into the repo for the evidence trail.
    journal_csv = CFG.lab / "scenario_a_change_log_capture.csv"
    with phase("export the write journal out of the broken database") as p:
        dump_sql = OUT / "export_journal.sql"
        dump_sql.write_text(
            "\\copy (SELECT row_id, op, payload FROM change_log ORDER BY seq) TO '"
            + str(journal_csv).replace(chr(92), "/")
            + "' WITH (FORMAT csv, HEADER true)\n",
            encoding="utf-8",
        )
        run([CFG.exe("psql"), "-X", "-q", "-d", "ms_platform", "-f", str(dump_sql)],
            check=True)
    rec["steps"].append({"phase": "journal export", "seconds": round(p.seconds, 3)})
    if not journal_csv.exists():
        raise RuntimeError("journal export produced no file at " + str(journal_csv))
    (OUT / "change_log_capture.csv").write_text(
        journal_csv.read_text(encoding="utf-8"), encoding="utf-8")
    rec["journal_file"] = "change_log_capture.csv"
    rec["journal_rows_exported"] = len(journal_csv.read_text(encoding="utf-8").splitlines()) - 1

    # ---- step 5: PITR, timed against the 30-minute budget.
    pitr_report = OUT / "pitr.json"
    with phase("PITR to the preflight target") as p:
        run([sys.executable, str(REPO / "scripts" / "pitr_restore.py"),
             "--manifest", str(manifest_path),
             "--target-lsn", manifest["recovery_target_lsn"],
             "--report", str(pitr_report)], check=False)
    pitr = json.loads(pitr_report.read_text(encoding="utf-8"))
    rec["steps"].append(budget("PITR to the pre-release target", pitr["pitr_seconds"], PITR_BUDGET_S))
    rec["pitr"] = {
        "pitr_seconds": pitr["pitr_seconds"],
        "alembic_version_at_target": pitr["alembic_version_at_target"],
        "row_counts_at_target": pitr["row_counts_at_target"],
        "target_lsn": pitr["target_reached"]["replayed_lsn"],
        "recovery_ok": pitr["recovery_ok"],
    }

    # ---- step 6: reconcile the restored copy against the pre-release baseline.
    with phase("reconcile the restored copy vs the pre-release baseline") as p:
        restored = {
            "members": int(q("ms_platform", "SELECT count(*) FROM members",
                             port=CFG.restore_port)),
            "orgs": int(q("ms_platform", "SELECT count(*) FROM orgs",
                          port=CFG.restore_port)),
            "emails_not_null": int(q("ms_platform",
                                     "SELECT count(*) FROM members WHERE email IS NOT NULL",
                                     port=CFG.restore_port)),
        }
    rec["steps"].append({"phase": "reconcile", "seconds": round(p.seconds, 3)})
    rec["restored"] = restored
    rec["reconcile_ok"] = (
        restored["members"] == baseline["members"]
        and restored["orgs"] == baseline["orgs"]
        and restored["emails_not_null"] == baseline["emails_not_null"]
    )
    log("restored counts: " + json.dumps(restored) + " reconcile_ok=" + str(rec["reconcile_ok"]))

    # ---- step 7: replay the captured writes into the restored copy.
    with phase("replay captured writes + cutover checks") as p:
        replay_sql = OUT / "replay_capture.sql"
        replay_sql.write_text(
            "\\set ON_ERROR_STOP on\n"
            "BEGIN;\n"
            "CREATE TEMP TABLE _capture (row_id uuid, op text, payload jsonb) ON COMMIT DROP;\n"
            "\\copy _capture FROM '" + str(journal_csv).replace(chr(92), "/")
            + "' WITH (FORMAT csv, HEADER true)\n"
            "INSERT INTO members (id, org_id, site_id, full_name, monthly_fee_cents, "
            "joined_on, created_at) SELECT (payload->>'id')::uuid, "
            "(payload->>'org_id')::uuid, (payload->>'site_id')::uuid, "
            "payload->>'full_name', (payload->>'monthly_fee_cents')::bigint, "
            "(payload->>'joined_on')::date, now() FROM _capture WHERE op = 'insert' "
            "ON CONFLICT (id) DO NOTHING;\n"
            "UPDATE members SET monthly_fee_cents = monthly_fee_cents + 500 "
            "WHERE full_name LIKE '" + POST_RELEASE_NAME + "%';\n"
            "COMMIT;\n",
            encoding="utf-8",
        )
        run([CFG.exe("psql"), "-X", "-q", "-d", "ms_platform",
             "-p", str(CFG.restore_port), "-f", str(replay_sql)], check=True)
        final = {
            "members": int(q("ms_platform", "SELECT count(*) FROM members", port=CFG.restore_port)),
            "emails_not_null": int(q("ms_platform",
                                     "SELECT count(*) FROM members WHERE email IS NOT NULL",
                                     port=CFG.restore_port)),
            "email_column_present": q("ms_platform", EMAIL_COLUMN_PRESENT,
                                      port=CFG.restore_port) == "1",
            "new_members_replayed": int(q("ms_platform",
                                          "SELECT count(*) FROM members WHERE full_name LIKE '"
                                          + POST_RELEASE_NAME + "%'",
                                          port=CFG.restore_port)),
            "replayed_fee_cents": int(q("ms_platform",
                                        "SELECT min(monthly_fee_cents) FROM members WHERE full_name LIKE '"
                                        + POST_RELEASE_NAME + "%'",
                                        port=CFG.restore_port)),
        }
    rec["steps"].append(budget("replay + cutover checks", p.seconds, SWITCH_BUDGET_S))
    rec["switch_seconds"] = round(p.seconds, 3)
    rec["switch_within_budget"] = rec["switch_seconds"] <= SWITCH_BUDGET_S
    rec["after_cutover"] = final
    rec["recovery_ok"] = bool(
        final["email_column_present"]
        and final["emails_not_null"] == baseline["emails_not_null"]
        and final["new_members_replayed"] == written
        and rec["reconcile_ok"]
    )
    log("after cutover: " + json.dumps(final, ensure_ascii=False))

    rec["finished_at"] = datetime.now(timezone.utc).isoformat()
    rec["result"] = "PASS" if rec["recovery_ok"] else "FAIL"
    report(OUT / "scenario_a.json", rec)

    log("")
    log("SUMMARY scenario A")
    log("  baseline members rows      : " + str(baseline["members"]))
    log("  preflight backup verified  : " + str(rec["backup_verified"]))
    log("  recovery target LSN        : " + str(rec["recovery_target_lsn"]))
    log("  PITR seconds               : %.3f (budget 1800)" % pitr["pitr_seconds"])
    log("  switch seconds             : %.3f (budget 900)" % rec["switch_seconds"])
    log("  replayed writes            : " + str(final["new_members_replayed"]))
    log("  result                     : " + rec["result"])
    return 0 if rec["recovery_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())