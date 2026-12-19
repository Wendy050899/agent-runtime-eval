from __future__ import annotations

from typing import Any

from app.domain.models import RunCheckpoint, VerificationCheck, VerificationResult
from app.rag.retriever import KnowledgeBase
from app.runtime.store import RuntimeStore


class IndependentVerifier:
    """Completion Contract verifier.

    It never trusts the planner's "finish" text or a tool's HTTP-200-style response. It re-reads
    external business tables (orders, tickets, refunds, side effects) and compares them to the
    expected end state derived from the original user request and the run's write idempotency keys.
    """

    def __init__(self, store: RuntimeStore, kb: KnowledgeBase) -> None:
        self.store = store
        self.kb = kb

    def verify(self, cp: RunCheckpoint) -> VerificationResult:
        checks: list[VerificationCheck] = []
        checks.append(
            VerificationCheck(
                name="no_pending_action",
                passed=cp.pending_action is None,
                expected=None,
                actual=cp.pending_action.tool_name if cp.pending_action else None,
            )
        )
        checks.append(
            VerificationCheck(
                name="no_unknown_outcome",
                passed=cp.unknown_call is None,
                expected=None,
                actual=cp.unknown_call.tool_name if cp.unknown_call else None,
            )
        )

        valid_citations = [
            citation
            for citation in cp.citations
            if isinstance(citation.get("chunk_id"), str) and self.kb.has_chunk(citation["chunk_id"])
        ]
        checks.append(
            VerificationCheck(
                name="policy_citation_present",
                passed=len(valid_citations) >= 1,
                expected=">=1 valid chunk_id from the local policy KB",
                actual=len(valid_citations),
                detail="Completion contract requires a RAG citation before any write decision.",
            )
        )

        intent = cp.request.intent
        write_keys: list[str] = list(cp.result.get("write_idempotency_keys", []))
        if intent == "refund":
            checks.extend(self._verify_refund(cp, write_keys))
        elif intent == "close_ticket":
            checks.extend(self._verify_close_ticket(cp, write_keys))
        else:
            checks.append(
                VerificationCheck(
                    name="supported_intent", passed=False, expected="refund|close_ticket", actual=intent
                )
            )

        failed = [check.name for check in checks if not check.passed]
        passed = len(failed) == 0
        summary = "all completion checks passed" if passed else "failed checks: " + ", ".join(failed)
        return VerificationResult(passed=passed, checks=checks, failed_checks=failed, summary=summary)

    def _verify_refund(self, cp: RunCheckpoint, write_keys: list[str]) -> list[VerificationCheck]:
        checks: list[VerificationCheck] = []
        req = cp.request
        order_id = req.order_id
        ticket_id = req.ticket_id
        amount = req.amount_cents

        keys_unique = sorted(set(write_keys))
        checks.append(
            VerificationCheck(
                name="single_write_attempt_key",
                passed=len(keys_unique) == 1 and len(write_keys) >= 1,
                expected="exactly one idempotency key for the refund",
                actual=keys_unique,
            )
        )
        key = keys_unique[0] if keys_unique else ""
        refunds = self.store.refunds_for_key(key) if key else []
        checks.append(
            VerificationCheck(
                name="refund_ledger_entry_count",
                passed=len(refunds) == 1,
                expected=1,
                actual=len(refunds),
                detail=f"idempotency_key={key}",
            )
        )
        refund = refunds[0] if refunds else None
        checks.append(
            VerificationCheck(
                name="refund_amount_matches_request",
                passed=refund is not None and amount is not None and refund.get("amount_cents") == amount,
                expected=amount,
                actual=refund.get("amount_cents") if refund else None,
            )
        )
        checks.append(
            VerificationCheck(
                name="refund_links_order_and_ticket",
                passed=refund is not None
                and refund.get("order_id") == order_id
                and refund.get("ticket_id") == ticket_id,
                expected={"order_id": order_id, "ticket_id": ticket_id},
                actual={
                    "order_id": refund.get("order_id") if refund else None,
                    "ticket_id": refund.get("ticket_id") if refund else None,
                },
            )
        )

        order = self.store.get_order(order_id)
        expected_refunded = amount or 0
        expected_status: str | None = None
        if order is not None:
            expected_status = (
                "REFUNDED" if expected_refunded >= int(order["amount_cents"]) else "PARTIALLY_REFUNDED"
            )
        checks.append(
            VerificationCheck(
                name="order_refunded_cents",
                passed=order is not None and int(order["refunded_cents"]) == expected_refunded,
                expected=expected_refunded,
                actual=int(order["refunded_cents"]) if order else None,
            )
        )
        checks.append(
            VerificationCheck(
                name="order_status_after_refund",
                passed=order is not None and order["status"] == expected_status,
                expected=expected_status,
                actual=order["status"] if order else None,
            )
        )

        ledger_sum = (
            sum(int(r["amount_cents"]) for r in self.store.refunds_for_order(order_id)) if order_id else 0
        )
        checks.append(
            VerificationCheck(
                name="ledger_sum_equals_order_refunded",
                passed=order is not None and ledger_sum == int(order["refunded_cents"]),
                expected=int(order["refunded_cents"]) if order else None,
                actual=ledger_sum,
                detail="guards against hidden duplicate ledger rows for the same order",
            )
        )

        effects = self.store.side_effects_for_run(cp.run_id)
        refund_effects = [e for e in effects if e["kind"] == "refund"]
        unexpected = [e for e in effects if e["kind"] != "refund"]
        checks.append(
            VerificationCheck(
                name="refund_side_effect_count",
                passed=len(refund_effects) == 1 and len(unexpected) == 0,
                expected={"refund": 1, "unexpected": 0},
                actual={"refund": len(refund_effects), "unexpected": len(unexpected)},
            )
        )
        checks.append(
            VerificationCheck(
                name="refund_effect_key_matches",
                passed=len(refund_effects) == 1 and refund_effects[0]["idempotency_key"] == key,
                expected=key,
                actual=refund_effects[0]["idempotency_key"] if refund_effects else None,
            )
        )

        ticket = self.store.get_ticket(ticket_id)
        checks.append(
            VerificationCheck(
                name="ticket_state_refunded",
                passed=ticket is not None and ticket.get("status") == "REFUNDED",
                expected="REFUNDED",
                actual=ticket.get("status") if ticket else None,
            )
        )
        return checks

    def _verify_close_ticket(self, cp: RunCheckpoint, write_keys: list[str]) -> list[VerificationCheck]:
        checks: list[VerificationCheck] = []
        ticket_id = cp.request.ticket_id
        ticket = self.store.get_ticket(ticket_id)
        checks.append(
            VerificationCheck(
                name="ticket_is_closed",
                passed=ticket is not None and ticket.get("status") == "CLOSED",
                expected="CLOSED",
                actual=ticket.get("status") if ticket else None,
            )
        )
        keys_unique = sorted(set(write_keys))
        checks.append(
            VerificationCheck(
                name="single_close_write_key",
                passed=len(keys_unique) == 1 and len(write_keys) >= 1,
                expected="exactly one idempotency key for ticket.close",
                actual=keys_unique,
            )
        )
        key = keys_unique[0] if keys_unique else ""
        effects = self.store.side_effects_for_run(cp.run_id)
        closes = [e for e in effects if e["kind"] == "ticket_close"]
        unexpected = [e for e in effects if e["kind"] != "ticket_close"]
        checks.append(
            VerificationCheck(
                name="ticket_close_side_effect_count",
                passed=len(closes) == 1 and len(unexpected) == 0,
                expected={"ticket_close": 1, "unexpected": 0},
                actual={"ticket_close": len(closes), "unexpected": len(unexpected)},
            )
        )
        checks.append(
            VerificationCheck(
                name="ticket_close_effect_key_matches",
                passed=len(closes) == 1 and closes[0]["idempotency_key"] == key,
                expected=key,
                actual=closes[0]["idempotency_key"] if closes else None,
            )
        )
        return checks


def failed_verification_details(result: VerificationResult) -> list[dict[str, Any]]:
    return [
        {"name": check.name, "expected": check.expected, "actual": check.actual, "detail": check.detail}
        for check in result.checks
        if not check.passed
    ]
