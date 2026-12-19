from __future__ import annotations

import time

import pytest

from app.agents.llm import MockLLMClient
from app.config import Settings
from app.domain.enums import ApprovalStatus
from app.domain.errors import RunBusy
from app.runtime.factory import build_engine
from app.runtime.store import RuntimeStore
from tests.conftest import POLICY_V1, make_refund_request


def _engine(settings: Settings, store: RuntimeStore):
    return build_engine(
        settings,
        store=store,
        policy_file=POLICY_V1,
        prompt_version="planner_v1",
        llm_client=MockLLMClient(),
    )


def test_run_lease_blocks_concurrent_resume_until_released(
    settings: Settings, store: RuntimeStore
) -> None:
    first = _engine(settings, store)
    cp = first.run_request(make_refund_request())
    approval = store.get_latest_approval(cp.run_id)
    assert approval is not None
    first.decide_approval(
        run_id=cp.run_id,
        approval_id=approval.approval_id,
        decision=ApprovalStatus.APPROVED,
        approver="supervisor",
    )
    assert store.acquire_lease(cp.run_id, "other-worker", ttl_seconds=30.0) is True
    second = _engine(settings, store)
    with pytest.raises(RunBusy):
        second.resume(cp.run_id)
    lease = store.get_run_lease(cp.run_id)
    assert lease is not None and lease["lease_owner"] == "other-worker" and lease["active"] is True
    store.release_lease(cp.run_id, "other-worker")
    done = second.resume(cp.run_id)
    assert done.state == "COMPLETED"
    assert len(store.refunds_for_order("ORD-1001")) == 1
    lease_after = store.get_run_lease(cp.run_id)
    assert lease_after is not None and lease_after["lease_owner"] is None


def test_expired_lease_can_be_taken_over(settings: Settings, store: RuntimeStore) -> None:
    first = _engine(settings, store)
    cp = first.run_request(make_refund_request())
    assert store.acquire_lease(cp.run_id, "dead-worker", ttl_seconds=0.0) is True
    time.sleep(0.01)
    assert store.acquire_lease(cp.run_id, "new-worker", ttl_seconds=30.0) is True
    lease = store.get_run_lease(cp.run_id)
    assert lease is not None and lease["lease_owner"] == "new-worker"
