"""Initial agent-runtime-eval schema.

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-19
"""

from __future__ import annotations

from alembic import op

from app.runtime.pg_store import PG_SCHEMA
from app.runtime.store import SCHEMA

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None

TABLES = [
    "orders",
    "tickets",
    "refunds",
    "idempotency_records",
    "side_effects",
    "faults",
    "runs",
    "checkpoints",
    "approvals",
    "tool_audits",
    "llm_calls",
    "rag_hits",
    "trace_events",
    "evaluations",
    "eval_case_results",
    "audit_chain_anchors",
]


def upgrade() -> None:
    bind = op.get_bind()
    ddl = PG_SCHEMA if bind.dialect.name == "postgresql" else SCHEMA
    for statement in ddl.split(";\n"):
        cleaned = statement.strip()
        if cleaned:
            op.execute(cleaned)


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE IF EXISTS {table}")
