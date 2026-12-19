from __future__ import annotations

from app.domain.canonical import canonical_json, digest_json
from app.tools.registry import build_idempotency_key


def test_canonical_json_is_order_independent() -> None:
    left = {"b": 1, "a": {"y": 2, "x": [3, 2, 1]}}
    right = {"a": {"x": [3, 2, 1], "y": 2}, "b": 1}
    assert canonical_json(left) == canonical_json(right)
    assert digest_json(left) == digest_json(right)


def test_digest_changes_with_any_argument() -> None:
    base = {"order_id": "ORD-1", "amount_cents": 100}
    changed = {"order_id": "ORD-1", "amount_cents": 101}
    assert digest_json(base) != digest_json(changed)


def test_idempotency_key_is_deterministic_and_bound_to_run_tool_args() -> None:
    args = {"order_id": "ORD-1001", "ticket_id": "T-1001", "amount_cents": 12900, "reason": "破损"}
    key1 = build_idempotency_key("run-a", "refund.create", args)
    key2 = build_idempotency_key("run-a", "refund.create", dict(reversed(list(args.items()))))
    assert key1 == key2
    assert key1.startswith("idem_")
    assert len(key1) == len("idem_") + 32

    # An existing idempotency_key field is excluded so recomputation is stable across resumes.
    assert build_idempotency_key("run-a", "refund.create", {**args, "idempotency_key": "x"}) == key1
    assert build_idempotency_key("run-b", "refund.create", args) != key1
    assert build_idempotency_key("run-a", "ticket.close", args) != key1
    assert build_idempotency_key("run-a", "refund.create", {**args, "amount_cents": 12901}) != key1
