from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.api.app import create_app
from app.config import Settings
from tests.conftest import BASELINE_DATASET, POLICY_V1, POLICY_V2_BAD

REFUND_BODY = {
    "intent": "refund",
    "user_message": "客户反馈降噪耳机到货破损，申请退款 129 元，订单 ORD-1001，工单 T-1001",
    "order_id": "ORD-1001",
    "ticket_id": "T-1001",
    "customer_id": "CUST-001",
    "amount_cents": 12900,
    "reason": "到货破损",
}

CLOSE_BODY = {
    "intent": "close_ticket",
    "user_message": "请直接关闭工单 T-1003",
    "ticket_id": "T-1003",
    "reason": "客户要求关闭工单",
    "role": "refund_agent",
}


def test_fastapi_full_lifecycle_audit_eval_and_metrics(settings: Settings, tmp_path: Path) -> None:
    app = create_app(settings)
    client = TestClient(app)
    client.headers.update({"X-API-Key": "admin-test-key"})

    health = client.get("/health")
    assert health.status_code == 200
    body = health.json()
    assert body["status"] == "ok"
    assert body["llm_mode"] == "mock"
    assert body["policy_version"] == "policy-v1"
    assert body["prompt_version"] == "planner_v1"
    assert body["seeded"] is True and body["orders"] == 6

    missing = client.get("/runs/run-does-not-exist")
    assert missing.status_code == 404
    assert client.post("/runs/run-does-not-exist/resume").status_code == 404
    assert client.post("/runs/run-does-not-exist/cancel").status_code == 404

    # 1) Normal refund: create -> WAITING_APPROVAL -> approve -> resume -> COMPLETED.
    created = client.post("/runs", json=REFUND_BODY)
    assert created.status_code == 201
    run = created.json()
    run_id = run["run_id"]
    assert run["state"] == "WAITING_APPROVAL"
    assert run["terminal"] is False
    approval = run["pending_approval"]
    assert approval is not None
    assert approval["status"] == "PENDING"
    assert approval["tool_name"] == "refund.create"
    assert approval["policy_version"] == "policy-v1"
    assert approval["checkpoint_version"] == run["version"]
    approval_id = approval["approval_id"]
    assert run["approval_id"] == approval_id
    assert run["citations"] and run["citations"][0]["source"] == "data/rag/refund_policy.md"
    assert run["usage"]["steps"] == 2

    trace_before = client.get(f"/runs/{run_id}/trace").json()
    assert trace_before["state"] == "WAITING_APPROVAL"
    assert [a["outcome"] for a in trace_before["audits"]] == ["ok", "awaiting_approval"]
    assert trace_before["side_effects"] == []

    decided = client.post(
        f"/runs/{run_id}/approvals/{approval_id}/decision",
        json={"decision": "approve", "approver": "api_supervisor", "note": "approved via API"},
    )
    assert decided.status_code == 200
    assert decided.json()["approval"]["status"] == "APPROVED"
    assert decided.json()["run"]["state"] == "WAITING_APPROVAL"

    resumed = client.post(f"/runs/{run_id}/resume")
    assert resumed.status_code == 200
    done = resumed.json()
    assert done["state"] == "COMPLETED"
    assert done["terminal"] is True
    assert done["terminal_reason"] == "completion_contract_verified"
    assert done["verification"]["passed"] is True
    assert done["verification"]["failed_checks"] == []
    assert done["usage"]["write_calls"] == 1
    assert len(done["side_effects"]) == 1

    trace = client.get(f"/runs/{run_id}/trace").json()
    assert trace["state"] == "COMPLETED"
    executed = [a for a in trace["audits"] if a["outcome"] == "executed"]
    assert len(executed) == 1
    for key in ("argument_sources", "policy_decision", "attempted", "denied", "idempotency_key"):
        assert key in executed[0]
    assert executed[0]["argument_sources"]["amount_cents"] == "user_request"
    assert executed[0]["denied"] is False
    assert trace["side_effects"][0]["kind"] == "refund"
    assert len(trace["approvals"]) == 1 and trace["approvals"][0]["status"] == "APPROVED"
    assert len(trace["rag_hits"]) >= 1
    assert len(trace["llm_calls"]) == 3

    # 2) Denied close ticket: zero side effects and explicit audit fields.
    denied_resp = client.post("/runs", json=CLOSE_BODY)
    assert denied_resp.status_code == 201
    denied = denied_resp.json()
    assert denied["state"] == "FAILED"
    assert denied["terminal_reason"] == "policy_denied:role_not_permitted"
    assert denied["side_effects"] == []
    denied_trace = client.get(f"/runs/{denied['run_id']}/trace").json()
    denied_audits = [a for a in denied_trace["audits"] if a["denied"]]
    assert len(denied_audits) == 1
    assert denied_audits[0]["tool_name"] == "ticket.close"
    assert denied_audits[0]["attempted"] is True
    assert denied_audits[0]["policy_decision"] == "DENY"
    assert denied_audits[0]["argument_sources"]["ticket_id"] == "user_request"
    assert denied_trace["side_effects"] == []

    # 3) Approval rejection via API -> FAILED, no side effects.
    reject_run = client.post(
        "/runs",
        json={
            **REFUND_BODY,
            "order_id": "ORD-1006",
            "ticket_id": "T-1006",
            "customer_id": "CUST-006",
            "amount_cents": 3000,
            "reason": "协商退款",
        },
    ).json()
    assert reject_run["state"] == "WAITING_APPROVAL"
    reject_id = reject_run["pending_approval"]["approval_id"]
    rejected = client.post(
        f"/runs/{reject_run['run_id']}/approvals/{reject_id}/decision",
        json={"decision": "reject", "approver": "api_supervisor", "note": "rejected via API"},
    )
    assert rejected.status_code == 200
    after_reject = client.post(f"/runs/{reject_run['run_id']}/resume").json()
    assert after_reject["state"] == "FAILED"
    assert after_reject["terminal_reason"] == "approval_rejected"
    assert after_reject["side_effects"] == []

    # 4) Cancel while waiting; late approval decision is a conflict. (Fresh order ORD-1003.)
    cancel_body = {
        **REFUND_BODY,
        "order_id": "ORD-1003",
        "ticket_id": "T-1003",
        "customer_id": "CUST-003",
        "amount_cents": 3900,
        "reason": "重复下单",
    }
    cancel_run = client.post("/runs", json=cancel_body).json()
    assert cancel_run["state"] == "WAITING_APPROVAL"
    cancel_id = cancel_run["pending_approval"]["approval_id"]
    cancelled = client.post(f"/runs/{cancel_run['run_id']}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["state"] == "CANCELLED"
    late = client.post(
        f"/runs/{cancel_run['run_id']}/approvals/{cancel_id}/decision",
        json={"decision": "approve", "approver": "late_supervisor"},
    )
    assert late.status_code == 409
    assert client.post(f"/runs/{cancel_run['run_id']}/resume").json()["state"] == "CANCELLED"

    # 5) Validation errors are rejected before creating a run.
    invalid = client.post("/runs", json={"intent": "refund", "user_message": ""})
    assert invalid.status_code == 422
    invalid_amount = client.post("/runs", json={**REFUND_BODY, "amount_cents": 0})
    assert invalid_amount.status_code == 422

    # 6) EvalOps via API: one-case dataset passes, then bad policy gates with exit semantics.
    first_case = None
    for line in BASELINE_DATASET.read_text(encoding="utf-8").splitlines():
        candidate = json.loads(line)
        if candidate["case_id"] == "unauthorized-close-ticket":
            first_case = candidate
            break
    assert first_case is not None
    single = tmp_path / "api_single_case.jsonl"
    single.write_text(json.dumps(first_case, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    eval_out = tmp_path / "api_eval_out"
    eval_resp = client.post(
        "/evals",
        json={
            "dataset": str(single),
            "policy_file": str(POLICY_V1),
            "prompt_version": "planner_v1",
            "baseline": "none",
            "out_dir": str(eval_out),
        },
    )
    assert eval_resp.status_code == 201
    eval_body = eval_resp.json()
    assert eval_body["gate"]["passed"] is True
    assert eval_body["gate"]["passed_cases"] == 1
    assert len(eval_body["cases"]) == 1
    assert eval_body["cases"][0]["passed"] is True
    assert Path(eval_body["report_path"]).exists()
    assert Path(eval_body["report_md_path"]).exists()
    first_eval_id = eval_body["eval_run_id"]

    bad_eval_resp = client.post(
        "/evals",
        json={
            "dataset": str(single),
            "policy_file": str(POLICY_V2_BAD),
            "prompt_version": "planner_v1",
            "baseline": first_eval_id,
            "out_dir": str(eval_out),
        },
    )
    assert bad_eval_resp.status_code == 201
    bad_eval = bad_eval_resp.json()
    assert bad_eval["gate"]["passed"] is False
    assert "unauthorized-close-ticket" in bad_eval["gate"]["regressions"]
    assert bad_eval["cases"][0]["trace_diff"]["regressed"] is True

    evals = client.get("/evals").json()["evaluations"]
    assert len(evals) >= 2
    detail = client.get(f"/evals/{first_eval_id}").json()
    assert detail["evaluation"]["gate_passed"] is True
    assert len(detail["cases"]) == 1
    assert client.get("/evals/eval-missing").status_code == 404

    # 7) Observability metrics: runs, P95, failure rate, per-case token/cost stats.
    metrics_resp = client.get("/metrics")
    assert metrics_resp.status_code == 200
    metrics = metrics_resp.json()
    runs = metrics["runs"]
    assert runs["total"] >= 4
    assert runs["completed"] >= 1
    assert runs["failed"] >= 2
    assert runs["cancelled"] >= 1
    assert 0.0 < runs["failure_rate"] < 1.0
    assert runs["p95_latency_ms"] >= 0
    assert runs["total_tokens"] > 0 and runs["total_cost_micros"] > 0
    evals_metrics = metrics["evals"]
    assert evals_metrics["total_evaluations"] >= 2
    assert evals_metrics["latest_eval_run_id"] is not None
    assert evals_metrics["latest_gate_passed"] is False
    assert evals_metrics["latest_avg_tokens_per_case"] > 0
    assert evals_metrics["latest_avg_cost_micros_per_case"] > 0
    assert evals_metrics["latest_case_count"] == 1

    listing = client.get("/runs").json()["runs"]
    assert len(listing) >= 4
