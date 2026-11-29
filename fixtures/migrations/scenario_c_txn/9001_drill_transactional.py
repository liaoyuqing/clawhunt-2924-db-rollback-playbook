"""DRILL ONLY - a purely transactional expand migration (scenario C2).

rollback-class: expand
rollback-owner: db-platform
rollback-note: Not part of the shipped train. Every statement runs inside the
  revision's transaction, so terminating the backend must roll the whole
  revision back: no column, no index, and alembic_version untouched.
"""

from __future__ import annotations

from alembic import op

revision = "9001_drill_transactional"
down_revision = "0006_reversible_change_log"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE members ADD COLUMN IF NOT EXISTS match_score smallint")
    op.execute("SELECT pg_sleep(15)")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_members_match_score ON members (match_score)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_members_match_score")
    op.execute("ALTER TABLE members DROP COLUMN IF EXISTS match_score")
