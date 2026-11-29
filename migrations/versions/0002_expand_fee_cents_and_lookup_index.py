"""expand: add monthly_fee_cents and a partial lookup index

rollback-class: expand
rollback-owner: db-platform
rollback-note: additive only. Preferred rollback path is to keep the added column
  and index in place and roll back the application version; the downgrade below
  exists for greenfield environments and must not be used in production.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002_expand_fee_cents"
down_revision = "0001_reversible_init"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("members", sa.Column("monthly_fee_cents", sa.BigInteger(), nullable=True))
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_members_org_active "
        "ON members (org_id, created_at DESC) "
        "WHERE deleted_at IS NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_members_org_active")
    op.drop_column("members", "monthly_fee_cents")
