from __future__ import annotations

from dataclasses import replace

from fastapi.testclient import TestClient

from app.api.app import create_app
from app.config import Settings

REFUND = {
    "intent": "refund",
    "user_message": "退款 129 元，订单 ORD-1001，工单 T-1001",
    "order_id": "ORD-1001",
    "ticket_id": "T-1001",
    "customer_id": "CUST-001",
    "amount_cents": 12900,
    "reason": "到货破损",
}


def test_api_key_authentication_and_rbac(settings: Settings) -> None:
    app = create_app(settings)
    anonymous = TestClient(app)
    health = anonymous.get("/health")
    assert health.status_code == 200
    assert anonymous.get("/runs").status_code == 401
    assert anonymous.get("/metrics").status_code == 401
    assert anonymous.get("/runs", headers={"X-API-Key": "invalid"}).status_code == 401

    viewer = TestClient(app, headers={"X-API-Key": "viewer-test-key"})
    operator = TestClient(app, headers={"X-API-Key": "operator-test-key"})
    approver = TestClient(app, headers={"X-API-Key": "approver-test-key"})

    assert viewer.get("/runs").status_code == 200
    metrics_resp = viewer.get("/metrics")
    assert metrics_resp.status_code == 200
    assert metrics_resp.headers.get("X-Trace-ID")
    assert metrics_resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert metrics_resp.headers.get("X-Frame-Options") == "DENY"
    prom = viewer.get("/metrics/prometheus")
    assert prom.status_code == 200
    assert "agent_runtime_runs_total" in prom.text
    assert "agent_runtime_eval_latest_gate_passed" in prom.text
    assert "agent_runtime_http_requests_total" in prom.text
    assert "agent_runtime_http_request_duration_seconds_bucket" in prom.text
    assert viewer.post("/runs", json=REFUND).status_code == 403
    assert operator.post("/evals", json={"dataset": "data/eval/baseline.jsonl"}).status_code == 403

    created = operator.post("/runs", json=REFUND)
    assert created.status_code == 201
    run = created.json()
    assert run["state"] == "WAITING_APPROVAL"
    approval_id = run["pending_approval"]["approval_id"]
    assert approver.post(
        f"/runs/{run['run_id']}/approvals/{approval_id}/decision",
        json={"decision": "approve", "approver": "forged-name", "note": "ok"},
    ).status_code == 200
    decided = viewer.get(f"/runs/{run['run_id']}/trace").json()
    assert decided["approvals"][0]["approver"] == "test-approver"

    assert viewer.post(f"/runs/{run['run_id']}/resume").status_code == 403
    resumed = operator.post(f"/runs/{run['run_id']}/resume")
    assert resumed.status_code == 200
    assert resumed.json()["state"] == "COMPLETED"
    verified = viewer.get(f"/runs/{run['run_id']}/audit/verify")
    assert verified.status_code == 200
    body = verified.json()
    assert body["audit_chain"]["ok"] is True
    assert body["trace_chain"]["ok"] is True


def test_api_rate_limit_returns_429_and_health_stays_open(settings: Settings) -> None:
    limited = replace(settings, api_rate_limit_per_minute=2)
    client = TestClient(create_app(limited), headers={"X-API-Key": "viewer-test-key"})
    assert client.get("/runs").status_code == 200
    assert client.get("/runs").status_code == 200
    blocked = client.get("/runs")
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1
    assert blocked.headers["X-Trace-ID"]
    assert blocked.json()["detail"] == "rate limit exceeded"
    # Health checks bypass the limiter so orchestrators can always probe the process.
    assert client.get("/health").status_code == 200
