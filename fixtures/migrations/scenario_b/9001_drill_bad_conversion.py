"""DRILL ONLY - the faulty release behind scenario B (wrong unit conversion).

rollback-class: destructive
rollback-owner: db-platform
rollback-note: Not part of the shipped train. The release was supposed to convert a
  USD fee into integer cents by multiplying by 100, but a copy-paste error
  multiplied by 1000 and also skipped the rows whose fee was below the plan
  floor. The schema is unchanged and the scaling is exact, so recovery is the
  data-repair path (scenario B), not a schema downgrade: the affected rows are
  recomputable in place, and the pre-change snapshot is the audit trail.
"""

from __future__ import annotations

from alembic import op

revision = "9001_drill_bad_conversion"
down_revision = "0006_reversible_change_log"
branch_labels = None
depends_on = None

# Rows whose id starts in the lower quarter of the hex alphabet, with a fee at or
# above the plan floor. The rows below the floor are left untouched, which is part
# of the defect: the conversion was supposed to cover every row with a fee.
TARGETED = "substr(id::text, 1, 2) < '40' AND monthly_fee_cents >= 1000"
WRONG_FACTOR = 1000


def upgrade() -> None:
    op.execute(
        "UPDATE members SET monthly_fee_cents = monthly_fee_cents * "
        + str(WRONG_FACTOR)
        + " WHERE " + TARGETED
    )
    op.execute(
        "COMMENT ON COLUMN members.monthly_fee_cents IS "
        "'whole cents; converted by release 2026-11-29-b (factor 1000, see incident ICT-2291)'"
    )


def downgrade() -> None:
    raise RuntimeError(
        "DRILL 9001_bad_conversion: the release overwrote the fee column in place, so "
        "no schema downgrade restores the values. Recovery is the data-repair path "
        "(scenario B): recompute the affected rows inside one transaction from the "
        "snapshot, or restore them from the pre-release backup when the conversion "
        "was lossy."
    )
