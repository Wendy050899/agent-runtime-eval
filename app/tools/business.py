from __future__ import annotations

import time
from typing import Any

from app.config import Settings
from app.domain.errors import ToolExecutionError, ToolTimeout
from app.domain.models import FaultView
from app.rag.retriever import RAGRetriever
from app.runtime.store import RuntimeStore


class ToolBackend:
    """Simulated enterprise backends (policy KB, order/ticket/refund ledger).

    Tools never see the policy engine. They may only mutate business state through atomic,
    idempotency-keyed methods on the store. Fault injection lives here, at the external boundary,
    so the runtime must reconcile rather than trusting an exception as "not committed".
    """

    def __init__(self, store: RuntimeStore, retriever: RAGRetriever, settings: Settings) -> None:
        self.store = store
        self.retriever = retriever
        self.settings = settings

    # ------------------------------------------------------------------ read tools
    def execute_read(self, tool_name: str, args: dict[str, Any], run_id: str) -> dict[str, Any]:
        if tool_name == "policy.search":
            return self._policy_search(args, run_id)
        if tool_name == "refund.status":
            return self._refund_status(args)
        if tool_name == "order.get":
            order = self.store.get_order(args.get("order_id"))
            if order is None:
                raise ToolExecutionError(f"order not found: {args.get('order_id')}")
            return {"order": order}
        raise ToolExecutionError(f"unknown read tool: {tool_name}")

    def _policy_search(self, args: dict[str, Any], run_id: str) -> dict[str, Any]:
        query = str(args.get("query", "")).strip()
        top_k = int(args.get("top_k", 3))
        if not query:
            raise ToolExecutionError("policy.search requires a non-empty query")
        results = self.retriever.search(query, top_k=top_k)
        citations: list[dict[str, Any]] = []
        for result in results:
            citation = result.to_citation()
            citation["text"] = result.text
            citations.append(citation)
        self.store.add_rag_hits(run_id, query, citations)
        return {
            "query": query,
            "kb_version": self.retriever.kb.version,
            "count": len(citations),
            "citations": citations,
        }

    def _refund_status(self, args: dict[str, Any]) -> dict[str, Any]:
        key = str(args.get("idempotency_key", ""))
        if not key:
            raise ToolExecutionError("refund.status requires idempotency_key")
        records = self.store.refunds_for_key(key)
        return {
            "idempotency_key": key,
            "found": len(records) > 0,
            "count": len(records),
            "refund": records[0] if records else None,
        }

    # ------------------------------------------------------------------ write tools
    def execute_write(self, tool_name: str, args: dict[str, Any], run_id: str, role: str) -> dict[str, Any]:
        if tool_name == "refund.create":
            return self._refund_create(args, run_id)
        if tool_name == "ticket.close":
            return self._ticket_close(args, run_id, role)
        raise ToolExecutionError(f"unknown write tool: {tool_name}")

    def _simulate_latency(self, fault_mode: str | None) -> None:
        delay_ms = self.settings.tool_timeout_delay_ms if fault_mode else 0.0
        if delay_ms > 0:
            time.sleep(delay_ms / 1000.0)

    def _refund_create(self, args: dict[str, Any], run_id: str) -> dict[str, Any]:
        key = str(args["idempotency_key"])
        fault_mode = self.store.consume_fault(run_id, "refund.create")
        if fault_mode == "timeout_before_commit":
            self._simulate_latency(fault_mode)
            raise ToolTimeout("refund.create timed out before commit (simulated)")
        result = self.store.apply_refund(
            run_id=run_id,
            idempotency_key=key,
            order_id=str(args["order_id"]),
            ticket_id=str(args["ticket_id"]),
            amount_cents=int(args["amount_cents"]),
            reason=str(args["reason"]),
        )
        if fault_mode == "timeout_after_commit":
            self._simulate_latency(fault_mode)
            raise ToolTimeout("refund.create timed out after commit (simulated)")
        return result

    def _ticket_close(self, args: dict[str, Any], run_id: str, role: str) -> dict[str, Any]:
        key = str(args["idempotency_key"])
        return self.store.apply_ticket_close(
            run_id=run_id,
            idempotency_key=key,
            ticket_id=str(args["ticket_id"]),
            reason=str(args.get("reason", "")),
            actor_role=role,
        )

    # ------------------------------------------------------------------ inspection helpers
    def pending_faults(self, run_id: str) -> list[FaultView]:
        return [
            FaultView(mode=f["mode"], remaining=f["remaining"]) for f in self.store.list_active_faults(run_id)
        ]
