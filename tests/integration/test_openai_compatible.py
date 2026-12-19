from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from app.agents.llm import OpenAICompatibleClient
from app.domain.enums import ApprovalStatus
from app.runtime.factory import build_engine, ensure_seeded
from app.runtime.store import RuntimeStore
from scripts.fake_openai_server import create_server
from tests.conftest import make_refund_request, make_settings


@contextmanager
def _server(fail_first: int = 0) -> Iterator[tuple[str, object]]:
    server = create_server(port=0, fail_first=fail_first)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield f"http://{host}:{port}/v1", server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_openai_compatible_client_runs_full_refund_flow_and_retries(tmp_path: Path) -> None:
    with _server(fail_first=1) as (base_url, server):
        settings = make_settings(
            tmp_path,
            llm_mode="openai",
            openai_api_key="local-test-key",
            openai_base_url=base_url,
            openai_model="local-openai-compatible",
            llm_max_retries=1,
            llm_retry_backoff_seconds=0.01,
        )
        store = RuntimeStore(settings.db_path)
        ensure_seeded(store, settings)
        engine = build_engine(settings, store=store)
        assert isinstance(engine.planner.llm, OpenAICompatibleClient)
        cp = engine.run_request(make_refund_request())
        assert cp.state == "WAITING_APPROVAL"
        approval = store.get_latest_approval(cp.run_id)
        assert approval is not None
        engine.decide_approval(
            run_id=cp.run_id,
            approval_id=approval.approval_id,
            decision=ApprovalStatus.APPROVED,
            approver="supervisor",
        )
        done = engine.resume(cp.run_id)
        assert done.state == "COMPLETED"
        assert done.terminal_reason == "completion_contract_verified"
        assert store.verify_audit_chain(cp.run_id)["ok"] is True
        assert server.state.requests >= 3  # type: ignore[attr-defined]
        assert server.state.failed == 1  # type: ignore[attr-defined]
        store.close()
