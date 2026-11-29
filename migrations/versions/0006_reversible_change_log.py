"""add change_log, the append-only journal used to replay post-release writes

rollback-class: reversible
rollback-owner: db-platform
rollback-note: new table with no inbound foreign keys and no readers until the
  audit service ships. Downgrade drops it; run the downgrade only after the app
  version that writes to it has been rolled back.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0006_reversible_change_log"
down_revision = "0005_sites_table"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "change_log",
        sa.Column("seq", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("org_id", postgresql.UUID(as_uuid=True)),
        sa.Column("site_id", postgresql.UUID(as_uuid=True)),
        sa.Column("table_name", sa.String(64), nullable=False),
        sa.Column("row_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("op", sa.String(8), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", postgresql.UUID(as_uuid=True)),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_change_log_table_seq", "change_log", ["table_name", "seq"])
    op.execute("CREATE INDEX ix_change_log_created_at ON change_log (created_at DESC)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_change_log_created_at")
    op.drop_index("ix_change_log_table_seq", table_name="change_log")
    op.drop_table("change_log")
