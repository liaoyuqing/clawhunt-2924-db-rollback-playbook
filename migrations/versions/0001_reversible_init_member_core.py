"""init member core tables (orgs, members)

rollback-class: reversible
rollback-owner: db-platform
rollback-note: downgrade drops the two tables it created; safe only while no later
  migration depends on them and the application version is rolled back first.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001_reversible_init"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "orgs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", postgresql.UUID(as_uuid=True)),
        sa.Column("site_id", postgresql.UUID(as_uuid=True)),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("industry", sa.String(64)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", postgresql.UUID(as_uuid=True)),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "members",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("orgs.id"), nullable=False),
        sa.Column("site_id", postgresql.UUID(as_uuid=True)),
        sa.Column("full_name", sa.String(80), nullable=False),
        sa.Column("email", sa.String(160)),
        sa.Column("legacy_plan_code", sa.String(16)),
        sa.Column("monthly_fee_usd", sa.Numeric(12, 2), nullable=False, server_default="0"),
        sa.Column("joined_on", sa.Date()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", postgresql.UUID(as_uuid=True)),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_members_org_id", "members", ["org_id"])


def downgrade() -> None:
    op.drop_index("ix_members_org_id", table_name="members")
    op.drop_table("members")
    op.drop_table("orgs")
