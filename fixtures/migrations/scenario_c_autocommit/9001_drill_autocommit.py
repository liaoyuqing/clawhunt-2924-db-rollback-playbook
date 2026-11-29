"""DRILL ONLY - an expand migration with a non-transactional segment (scenario C1).

rollback-class: expand
rollback-owner: db-platform
rollback-note: Not part of the shipped train. The column is added transactionally,
  then the index is built inside autocommit_block() because CREATE INDEX
  CONCURRENTLY cannot run in a transaction. That split is exactly why an
  interrupted run can leave the structure half-built while alembic_version still
  points at the previous revision.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "9001_drill_autocommit"
down_revision = "0006_reversible_change_log"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Idempotent on purpose: the resume path re-runs this revision after an
    # interruption, and ADD COLUMN must not fail with 42701.
    op.execute("ALTER TABLE members ADD COLUMN IF NOT EXISTS match_score smallint")
    with op.get_context().autocommit_block():
        # Long enough for the drill to terminate the backend mid-flight.
        op.execute("SELECT pg_sleep(6)")
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_members_match_score "
            "ON members (match_score)"
        )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_members_match_score")
    op.execute("ALTER TABLE members DROP COLUMN IF EXISTS match_score")
