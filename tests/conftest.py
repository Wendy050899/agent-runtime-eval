from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from app.agents.llm import MockLLMClient
from app.config import Settings
from app.domain.models import BudgetOverrides, FaultSpec, RunRequest
from app.runtime.engine import RuntimeEngine
from app.runtime.factory import build_engine, ensure_seeded
from app.runtime.store import RuntimeStore

REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = REPO_ROOT / "data"
POLICY_V1 = DATA_DIR / "policies" / "policy-v1.json"
POLICY_V2_BAD = DATA_DIR / "policies" / "policy-v2-bad.json"
BASELINE_DATASET = DATA_DIR / "eval" / "baseline.jsonl"
SNAPSHOT_V1 = DATA_DIR / "snapshots" / "snap-v1.json"


def make_settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "db_path": tmp_path / "runtime.db",
        "data_dir": DATA_DIR,
        "artifacts_dir": tmp_path / "artifacts",
        "local_state_dir": tmp_path / "local_state",
        "llm_mode": "mock",
        "policy_file": POLICY_V1,
        "prompt_version": "planner_v1",
        "tool_timeout_delay_ms": 0.0,
        "log_level": "ERROR",
        "api_auth_required": True,
        "api_rate_limit_per_minute": 0,
        "api_keys": {
            "admin-test-key": "admin:test-admin",
            "operator-test-key": "operator:test-operator",
            "approver-test-key": "approver:test-approver",
            "viewer-test-key": "viewer:test-viewer",
        },
    }
    values.update(overrides)
    settings = Settings(**values)  # type: ignore[arg-type]
    settings.ensure_dirs()
    return settings


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path)


@pytest.fixture
def store(settings: Settings) -> Iterator[RuntimeStore]:
    runtime_store = RuntimeStore(settings.db_path)
    ensure_seeded(runtime_store, settings)
    try:
        yield runtime_store
    finally:
        runtime_store.close()


@pytest.fixture
def engine(settings: Settings, store: RuntimeStore) -> RuntimeEngine:
    return build_engine(
        settings,
        store=store,
        policy_file=POLICY_V1,
        prompt_version="planner_v1",
        llm_client=MockLLMClient(),
    )


def make_refund_request(
    *,
    order_id: str = "ORD-1001",
    ticket_id: str = "T-1001",
    customer_id: str = "CUST-001",
    amount_cents: int = 12900,
    reason: str = "到货破损",
    faults: list[FaultSpec] | None = None,
    budget: BudgetOverrides | None = None,
) -> RunRequest:
    return RunRequest(
        intent="refund",
        user_message=f"客户申请退款 {amount_cents} 分，订单 {order_id}，工单 {ticket_id}",
        order_id=order_id,
        ticket_id=ticket_id,
        customer_id=customer_id,
        amount_cents=amount_cents,
        reason=reason,
        faults=faults or [],
        budget=budget,
    )


def make_close_request(
    *,
    ticket_id: str = "T-1003",
    role: str = "refund_agent",
    reason: str = "客户要求关闭工单",
) -> RunRequest:
    return RunRequest(
        intent="close_ticket",
        user_message=f"请关闭工单 {ticket_id}",
        ticket_id=ticket_id,
        reason=reason,
        role=role,
    )
