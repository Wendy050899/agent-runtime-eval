"""Use double precision for lease expiry so epoch-second leases do not round to the past.

Revision ID: 0003_lease_precision
Revises: 0002_audit_anchors
Create Date: 2026-12-19
"""

from __future__ import annotations

from alembic import op

revision = "0003_lease_precision"
down_revision = "0002_audit_anchors"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("ALTER TABLE runs ALTER COLUMN lease_expires_at TYPE DOUBLE PRECISION")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("ALTER TABLE runs ALTER COLUMN lease_expires_at TYPE REAL")
