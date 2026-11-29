"""expand: add resource_listings for the matchmaking module

rollback-class: expand
rollback-owner: db-platform
rollback-note: new table only, no writes from any released code path until the
  matchmaking service ships. Rollback = keep the table, roll back the app.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0004_expand_resource_listings"
down_revision = "0003_destructive_drop_legacy_fee"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "resource_listings",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("orgs.id"), nullable=False),
        sa.Column("site_id", postgresql.UUID(as_uuid=True)),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("category", sa.String(48)),
        sa.Column("price_cents", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", postgresql.UUID(as_uuid=True)),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.drop_table("resource_listings")
