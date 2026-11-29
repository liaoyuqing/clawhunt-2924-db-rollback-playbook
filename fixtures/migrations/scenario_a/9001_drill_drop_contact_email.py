"""DRILL ONLY - the faulty release behind scenario A (accidental column drop).

rollback-class: destructive
rollback-owner: db-platform
rollback-note: Not part of the shipped migration train. scripts/drill_common.py
  copies this file into migrations/versions only for scenario A. It drops
  members.email because the refactor wrongly assumed the CRM service owned that
  column while the member portal still selected it.
"""

from __future__ import annotations

from alembic import op

revision = "9001_drill_drop_contact_email"
down_revision = "0006_reversible_change_log"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_column("members", "email")


def downgrade() -> None:
    raise RuntimeError(
        "DRILL 9001 dropped members.email without copying its values anywhere, so "
        "there is no in-place downgrade. Recovery is PITR to the preflight target; "
        "see docs/03-scenarios.md scenario A."
    )
