"""Scenario B: a data conversion ran with the wrong unit rule.

Incident shape
  9001_drill_bad_conversion was supposed to convert a USD fee into integer cents
  by multiplying by 100, but a copy-paste error multiplied by 1000, and it only
  covered the rows whose fee was at or above the plan floor. Two consequences:

    * the schema is untouched, so a schema downgrade cannot help; the release
      overwrote values in place;
    * the scaling is exact, so every affected row is recomputable as
      monthly_fee_cents / 1000, and the repair can be *proved* by comparing the
      affected subset with a fingerprint taken before the release.

  A lossy conversion (truncation, unit mixing) would not be recomputable and
  would have to go through the point-in-time recovery path of scenario A.

Runbook path (docs/03-scenarios.md, scenario B)
  1. freeze the writer path for the affected rows
  2. measure the blast radius with the exact predicate the repair will use
  3. dry run with a wrong expectation: it must roll back, create no snapshot and
     leave the data bit-for-bit unchanged
  4. run scripts/sql/repair_template.sql with the measured count
  5. prove the repair: the affected subset fingerprint must match the pre-release
     fingerprint, and the snapshot must hold the pre-change values
  6. keep _bak_members_<date> for 30 days; the purge job finds it by its comment

Usage:  python scripts/scenario_b_bad_conversion.py
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.lib.lab import CFG, log, run  # noqa: E402
from scripts.drill_common import (  # noqa: E402
    REPO,
    budget,
    current_version_num,
    fresh_lab,
    phase,
    psql_file,
    q,
    report,
    seed,
    upgrade,
)

OUT = REPO / "reports" / "scenario_b"
SNAP = "_bak_members_20261129"
# The release targeted this half of the table; the ids are UUID hex prefixes.
SUBSET = "substr(id::text, 1, 2) < '40'"
WRONG_FACTOR = 1000
PLAN_FLOOR_CENTS = 1000
# After the fault an affected row carries fee * 1000, i.e. at least 1,000,000
# cents. That is the predicate the repair uses, and it is measured before it runs.
FAULT_PREDICATE = (SUBSET + " AND monthly_fee_cents >= "
                   + str(WRONG_FACTOR * PLAN_FLOOR_CENTS))


def fingerprint(predicate: str = SUBSET, port: int | None = None) -> dict:
    """Order-independent fingerprint of a row set, used to prove a repair."""
    return {
        "rows": int(q("ms_platform",
                      "SELECT count(*) FROM members WHERE " + predicate, port=port)),
        "sum_cents": int(q("ms_platform",
                           "SELECT coalesce(sum(monthly_fee_cents), 0) FROM members WHERE "
                           + predicate, port=port)),
        "hash": q("ms_platform",
                  "SELECT coalesce(sum(hashtext(id::text || ':' || monthly_fee_cents::text)), "
                  "0)::text FROM members WHERE " + predicate, port=port),
    }


def invariant(port: int | None = None) -> dict:
    """Table-wide checks that must hold before and after any repair."""
    return {
        "rows": int(q("ms_platform", "SELECT count(*) FROM members", port=port)),
        "null_fee": int(q("ms_platform",
                          "SELECT count(*) FROM members WHERE monthly_fee_cents IS NULL",
                          port=port)),
        "mrr_cents": int(q("ms_platform",
                           "SELECT coalesce(sum(monthly_fee_cents), 0) FROM members",
                           port=port)),
    }


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    rec = {
        "scenario": "B: wrong data conversion",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "steps": [],
        "parameters": {"wrong_factor": WRONG_FACTOR,
                       "plan_floor_cents": PLAN_FLOOR_CENTS,
                       "subset_predicate": SUBSET,
                       "repair_predicate": FAULT_PREDICATE},
    }

    with phase("build lab and apply migration train") as p:
        fresh_lab("scenario_b")
    rec["steps"].append(budget("build lab + alembic upgrade head", p.seconds, 300))

    with phase("load fictional seed data") as p:
        seed("seed_0005.sql")
    rec["steps"].append({"phase": "seed", "seconds": round(p.seconds, 3)})

    rec["revision_before_release"] = current_version_num()
    rec["before_invariant"] = invariant()
    rec["before_subset"] = fingerprint(SUBSET)
    rec["before_eligible_rows"] = int(q(
        "ms_platform",
        "SELECT count(*) FROM members WHERE " + SUBSET +
        " AND monthly_fee_cents >= " + str(PLAN_FLOOR_CENTS)))
    log("before: " + json.dumps(rec["before_invariant"]))
    log("before subset: " + json.dumps(rec["before_subset"])
        + " eligible=" + str(rec["before_eligible_rows"]))

    # ---- 1) the faulty release overwrites the fee column in place.
    with phase("apply the faulty release (wrong unit conversion)") as p:
        rc, _ = upgrade("9001_drill_bad_conversion")
    rec["steps"].append({"phase": "faulty release", "seconds": round(p.seconds, 3), "rc": rc})
    rec["revision_after_release"] = current_version_num()
    rec["structure_intact"] = bool(
        q("ms_platform", "SELECT to_regclass('public.members') IS NOT NULL") == "t"
        and q("ms_platform",
              "SELECT data_type FROM information_schema.columns "
              "WHERE table_name = 'members' AND column_name = 'monthly_fee_cents'")
        == "bigint")

    rec["after_fault_invariant"] = invariant()
    rec["after_fault_subset"] = fingerprint(SUBSET)
    rec["after_fault_targeted"] = fingerprint(FAULT_PREDICATE)
    rec["fault_sample"] = json.loads(q(
        "ms_platform",
        "SELECT coalesce(jsonb_agg(t), '[]'::jsonb)::text FROM ("
        "SELECT full_name, monthly_fee_cents FROM members WHERE " + FAULT_PREDICATE +
        " ORDER BY full_name LIMIT 5) t"))
    rec["untouched_sample"] = json.loads(q(
        "ms_platform",
        "SELECT coalesce(jsonb_agg(t), '[]'::jsonb)::text FROM ("
        "SELECT full_name, monthly_fee_cents FROM members WHERE NOT (" + SUBSET +
        ") ORDER BY full_name LIMIT 3) t"))

    # Detection: the schema has no constraint that a fee is too large, so the
    # release was caught by the aggregate revenue alert, not by a per-row check.
    ratio = (rec["after_fault_invariant"]["mrr_cents"]
             / max(1, rec["before_invariant"]["mrr_cents"]))
    rec["detection"] = {
        "mrr_ratio_after_over_before": round(ratio, 3),
        "per_row_upper_bound_in_schema": False,
        "detected_by": "monthly-recurring-revenue alert: the total fee sum moved "
                       "far beyond the planned change of the release while every "
                       "row remained a positive integer of cents",
        "targeted_rows": rec["after_fault_targeted"]["rows"],
        "targeted_sum_ratio": round(
            rec["after_fault_targeted"]["sum_cents"]
            / max(1, rec["before_eligible_rows"] * PLAN_FLOOR_CENTS), 3),
    }
    log("after fault: " + json.dumps(rec["after_fault_invariant"]))
    log("MRR ratio after/before: %.3f" % ratio)

    # ---- 2) blast radius, measured with the exact predicate the repair uses.
    with phase("measure affected rows with the repair predicate") as p:
        affected = int(q("ms_platform",
                         "SELECT count(*) FROM members WHERE " + FAULT_PREDICATE))
        recomputable = int(q(
            "ms_platform",
            "SELECT count(*) FROM members WHERE " + FAULT_PREDICATE +
            " AND (monthly_fee_cents / " + str(WRONG_FACTOR) + ") * "
            + str(WRONG_FACTOR) + " = monthly_fee_cents"))
    rec["steps"].append({"phase": "measure", "seconds": round(p.seconds, 3)})
    rec["affected_rows"] = affected
    rec["recomputable_rows"] = recomputable
    rec["predicate_matches_release_targets"] = affected == rec["before_eligible_rows"]
    rec["exact_inverse_possible"] = recomputable == affected
    log("affected=%d recomputable=%d" % (affected, recomputable))

    # ---- 3) dry run: a wrong expectation must roll back and change nothing.
    with phase("dry run with a deliberately wrong expected count") as p:
        rc_dry, out_dry = psql_file(
            "ms_platform",
            REPO / "scripts" / "sql" / "repair_template.sql",
            {
                "table": "members",
                "snap_date": "20261129",
                "expected_rows": str(affected + 7),
                "where_clause": FAULT_PREDICATE,
                "set_clause": "monthly_fee_cents = monthly_fee_cents / " + str(WRONG_FACTOR),
            },
            check=False,
        )
        (OUT / "dryrun_wrong_expectation.log").write_text(out_dry, encoding="utf-8")
    rec["steps"].append({"phase": "dry run", "seconds": round(p.seconds, 3)})
    snap_after_dry = q("ms_platform",
                       "SELECT to_regclass('public." + SNAP + "') IS NOT NULL")
    rec["dryrun"] = {
        "rc": rc_dry,
        "rolled_back": rc_dry != 0,
        "snapshot_absent": snap_after_dry == "f",
        "data_unchanged": fingerprint(SUBSET) == rec["after_fault_subset"],
        "log": "dryrun_wrong_expectation.log",
        "abort_message": [ln.strip() for ln in out_dry.splitlines() if "ABORT" in ln],
    }
    log("dry run rc=%d snapshot_absent=%s data_unchanged=%s"
        % (rc_dry, rec["dryrun"]["snapshot_absent"], rec["dryrun"]["data_unchanged"]))

    # ---- 4) the real repair.
    with phase("run the repair template") as p:
        rc, out = psql_file(
            "ms_platform",
            REPO / "scripts" / "sql" / "repair_template.sql",
            {
                "table": "members",
                "snap_date": "20261129",
                "expected_rows": str(affected),
                "where_clause": FAULT_PREDICATE,
                "set_clause": "monthly_fee_cents = monthly_fee_cents / " + str(WRONG_FACTOR),
            },
            check=False,
        )
        (OUT / "repair_run.log").write_text(out, encoding="utf-8")
    rec["steps"].append({"phase": "repair", "seconds": round(p.seconds, 3), "rc": rc})
    rec["repair_rc"] = rc
    rec["repair_committed"] = rc == 0 and "COMMIT" in out

    rec["after_repair_invariant"] = invariant()
    rec["after_repair_subset"] = fingerprint(SUBSET)
    rec["repair_reproduces_pre_release_values"] = (
        rec["after_repair_subset"]["hash"] == rec["before_subset"]["hash"])
    rec["repair_ok"] = bool(
        rec["repair_committed"]
        and rec["repair_reproduces_pre_release_values"]
        and rec["after_repair_invariant"]["mrr_cents"]
        == rec["before_invariant"]["mrr_cents"]
    )
    log("after repair: " + json.dumps(rec["after_repair_invariant"]))
    log("repair reproduces pre-release checksum: "
        + str(rec["repair_reproduces_pre_release_values"]))

    # ---- 5) snapshot: exists, holds the pre-change values, is labelled.
    with phase("verify the snapshot table") as p:
        snap_exists = q("ms_platform", "SELECT to_regclass('public." + SNAP + "') IS NOT NULL")
        snap_rows = q("ms_platform", "SELECT count(*) FROM " + SNAP)
        snap_sum = q("ms_platform", "SELECT coalesce(sum(monthly_fee_cents), 0) FROM " + SNAP)
        snap_comment = q(
            "ms_platform",
            "SELECT obj_description('public." + SNAP + "'::regclass, 'pg_class')")
        snap_cols = q(
            "ms_platform",
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = '" + SNAP + "'")
        member_cols = q(
            "ms_platform",
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'members'")
    rec["steps"].append({"phase": "verify snapshot", "seconds": round(p.seconds, 3)})
    rec["snapshot"] = {
        "name": SNAP,
        "exists": snap_exists == "t",
        "rows": int(snap_rows),
        "matches_affected": int(snap_rows) == affected,
        "sum_matches_faulted_sum": int(snap_sum) == rec["after_fault_targeted"]["sum_cents"],
        "column_count": int(snap_cols),
        "columns_match_source": int(snap_cols) == int(member_cols),
        "retention_comment": snap_comment,
        "retention_days": 30,
    }
    log("snapshot: " + json.dumps(rec["snapshot"], ensure_ascii=False))

    # ---- 6) the purge job finds the snapshot from its comment alone.
    with phase("retention job discovery") as p:
        due = q(
            "ms_platform",
            "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relname LIKE '_bak%' "
            "AND obj_description(c.oid, 'pg_class') LIKE 'repair snapshot%'")
    rec["steps"].append({"phase": "retention discovery", "seconds": round(p.seconds, 3)})
    rec["retention_job_sees"] = int(due)

    # ---- 7) undo from the snapshot: the audit trail must be usable.
    with phase("exercise the snapshot-based undo") as p:
        undo_sql = OUT / "undo_from_snapshot.sql"
        undo_sql.write_text(
            "\\set ON_ERROR_STOP on\n"
            "BEGIN;\n"
            "SET LOCAL lock_timeout = '5s';\n"
            "UPDATE members m SET monthly_fee_cents = b.monthly_fee_cents\n"
            "  FROM " + SNAP + " b WHERE m.id = b.id;\n"
            "COMMIT;\n",
            encoding="utf-8",
        )
        rc_undo, out_undo = run([CFG.exe("psql"), "-X", "-q", "-d", "ms_platform",
                                 "-f", str(undo_sql)], check=False)
        (OUT / "undo_run.log").write_text(out_undo, encoding="utf-8")
        rec["after_undo_subset"] = fingerprint(SUBSET)
    rec["steps"].append({"phase": "undo from snapshot", "seconds": round(p.seconds, 3),
                         "rc": rc_undo})
    rec["undo_restores_fault_state"] = (
        rec["after_undo_subset"]["hash"] == rec["after_fault_subset"]["hash"])

    rec["recovery_ok"] = bool(
        rec["repair_ok"]
        and rec["exact_inverse_possible"]
        and rec["predicate_matches_release_targets"]
        and rec["snapshot"]["matches_affected"]
        and rec["snapshot"]["sum_matches_faulted_sum"]
        and rec["snapshot"]["columns_match_source"]
        and rec["dryrun"]["rolled_back"]
        and rec["dryrun"]["snapshot_absent"]
        and rec["dryrun"]["data_unchanged"]
        and rec["undo_restores_fault_state"]
        and rec["retention_job_sees"] >= 1
    )
    rec["finished_at"] = datetime.now(timezone.utc).isoformat()
    rec["result"] = "PASS" if rec["recovery_ok"] else "FAIL"
    report(OUT / "scenario_b.json", rec)

    log("")
    log("SUMMARY scenario B")
    log("  affected rows                : %d" % affected)
    log("  MRR ratio after/before       : " + str(rec["detection"]["mrr_ratio_after_over_before"]))
    log("  exact inverse possible       : " + str(rec["exact_inverse_possible"]))
    log("  dry run rolled back          : " + str(rec["dryrun"]["rolled_back"]))
    log("  dry run left no snapshot     : " + str(rec["dryrun"]["snapshot_absent"]))
    log("  repair rc                    : %d" % rc)
    log("  repair == pre-release hash   : " + str(rec["repair_reproduces_pre_release_values"]))
    log("  snapshot rows                : %d" % rec["snapshot"]["rows"])
    log("  retention job sees           : %d" % rec["retention_job_sees"])
    log("  undo restores fault state    : " + str(rec["undo_restores_fault_state"]))
    log("  result                       : " + rec["result"])
    return 0 if rec["recovery_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
