"""destructive: backfill cents, then drop legacy fee columns

rollback-class: destructive
rollback-owner: db-platform
rollback-note: drops members.legacy_plan_code and members.monthly_fee_usd after a
  backfill into monthly_fee_cents, then makes the new column NOT NULL. There is no
  in-place downgrade: the pre-release logical backup plus a PITR target are the only
  recovery path. Pre-flight: scripts/preflight_backup.py must have produced a
  verified backup manifest for this release.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003_destructive_drop_legacy_fee"
down_revision = "0002_expand_fee_cents"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1) backfill with an exact round-half-up conversion, not a float cast.
    op.execute(
        "UPDATE members "
        "SET monthly_fee_cents = ROUND(monthly_fee_usd * 100)::bigint "
        "WHERE monthly_fee_cents IS NULL"
    )
    # 2) guard: abort the release if any row is still unbackfilled.
    op.execute(
        "DO $$ DECLARE missing bigint; "
        "BEGIN SELECT count(*) INTO missing FROM members WHERE monthly_fee_cents IS NULL; "
        "IF missing > 0 THEN RAISE EXCEPTION 'backfill incomplete: % rows', missing; END IF; END $$;"
    )
    op.alter_column("members", "monthly_fee_cents", nullable=False)
    # 3) destructive part: drop the legacy columns.
    op.drop_column("members", "legacy_plan_code")
    op.drop_column("members", "monthly_fee_usd")


def downgrade() -> None:
    raise RuntimeError(
        "0003 is destructive and has no in-place downgrade. Follow docs/02-rollback-runbook.md: "
        "PITR to the pre-release target recorded in the backup manifest, then replay the "
        "post-release writes captured by scripts/capture_writes.sql."
    )
