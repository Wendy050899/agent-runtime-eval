"""Add audit/trace chain anchors for truncation detection.

Revision ID: 0002_audit_anchors
Revises: 0001_initial
Create Date: 2026-12-19
"""

from __future__ import annotations

from alembic import op

revision = "0002_audit_anchors"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """CREATE TABLE IF NOT EXISTS audit_chain_anchors (
            run_id TEXT PRIMARY KEY,
            audit_count INTEGER NOT NULL DEFAULT 0,
            audit_head TEXT NOT NULL DEFAULT '',
            trace_count INTEGER NOT NULL DEFAULT 0,
            trace_head TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        )"""
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS audit_chain_anchors")
