from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from app.config import Settings
from app.domain.canonical import digest_json
from app.domain.enums import ApprovalStatus, PolicyDecision, ToolKind
from app.domain.errors import AgentRuntimeError, ApprovalNotFound, ToolTimeout
from app.domain.models import ToolOutcome
from app.logging_config import get_logger
from app.policy.engine import PolicyEngine, PolicyEvaluation
from app.runtime.store import RuntimeStore
from app.tools.business import ToolBackend

logger = get_logger("tools.registry")

TOOL_KINDS: dict[str, ToolKind] = {
    "policy.search": ToolKind.READ,
    "refund.status": ToolKind.READ,
    "order.get": ToolKind.READ,
    "refund.create": ToolKind.WRITE,
    "ticket.close": ToolKind.WRITE,
}


def build_idempotency_key(run_id: str, tool_name: str, args: dict[str, Any]) -> str:
    """Deterministic business idempotency key bound to run + tool + arguments (excluding any key)."""
    stable_args = {k: v for k, v in args.items() if k != "idempotency_key"}
    digest = digest_json({"run_id": run_id, "tool": tool_name, "args": stable_args})
    return f"idem_{digest[:32]}"


@dataclass(frozen=True)
class PreparedCall:
    tool_name: str
    kind: ToolKind
    args: dict[str, Any]
    argument_sources: dict[str, str]
    args_digest: str
    idempotency_key: str | None
    evaluation: PolicyEvaluation
    facts: dict[str, Any]


class ToolRegistry:
    """The only execution path for tools: policy_check -> audit -> (optional approval) -> execute."""

    def __init__(
        self, store: RuntimeStore, backend: ToolBackend, policy: PolicyEngine, settings: Settings
    ) -> None:
        self.store = store
        self.backend = backend
        self.policy = policy
        self.settings = settings

    def kind_of(self, tool_name: str) -> ToolKind:
        return TOOL_KINDS.get(tool_name, ToolKind.WRITE)

    def prepare(
        self,
        *,
        run_id: str,
        tool_name: str,
        args: dict[str, Any],
        argument_sources: dict[str, str],
        role: str,
        idempotency_key: str | None = None,
    ) -> PreparedCall:
        kind = self.kind_of(tool_name)
        full_args = dict(args)
        sources = dict(argument_sources)
        key: str | None = None
        if kind == ToolKind.WRITE:
            key = (
                idempotency_key
                or (str(full_args["idempotency_key"]) if full_args.get("idempotency_key") else None)
                or build_idempotency_key(run_id, tool_name, full_args)
            )
            full_args["idempotency_key"] = key
            sources["idempotency_key"] = "derived"
        digest = digest_json(full_args)
        facts = self.store.policy_facts(tool_name, full_args)
        evaluation = self.policy.evaluate(
            tool=tool_name,
            args=full_args,
            role=role,
            argument_sources=sources,
            facts=facts,
        )
        return PreparedCall(
            tool_name=tool_name,
            kind=kind,
            args=full_args,
            argument_sources=sources,
            args_digest=digest,
            idempotency_key=key,
            evaluation=evaluation,
            facts=facts,
        )

    def execute(
        self,
        *,
        run_id: str,
        tool_name: str,
        args: dict[str, Any],
        argument_sources: dict[str, str],
        role: str,
        approval_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> ToolOutcome:
        prepared = self.prepare(
            run_id=run_id,
            tool_name=tool_name,
            args=args,
            argument_sources=argument_sources,
            role=role,
            idempotency_key=idempotency_key,
        )
        kind = prepared.kind
        decision = prepared.evaluation
        policy_decision = decision.decision.value
        policy_reason = decision.reason_code

        # 1. Deterministic policy denial: never execute, always audit attempted+denied.
        if decision.decision == PolicyDecision.DENY:
            return self._deny(
                run_id=run_id,
                prepared=prepared,
                role=role,
                policy_decision=policy_decision,
                policy_reason=policy_reason,
                detail=decision.message,
            )

        # 2. Approval-required tools need a persisted APPROVED contract bound to exact args/version.
        if decision.decision == PolicyDecision.REQUIRE_APPROVAL:
            if not approval_id:
                return self._deny(
                    run_id=run_id,
                    prepared=prepared,
                    role=role,
                    policy_decision=policy_decision,
                    policy_reason="approval_required",
                    detail="approval-required tool invoked without an approval contract",
                )
            mismatch = self._validate_approval(
                run_id=run_id,
                approval_id=approval_id,
                prepared=prepared,
            )
            if mismatch is not None:
                return self._deny(
                    run_id=run_id,
                    prepared=prepared,
                    role=role,
                    policy_decision=policy_decision,
                    policy_reason=mismatch,
                    detail="approval contract failed runtime re-validation",
                )

        # 3. Execute the tool, record result/timeout/error and emit trace.
        started = time.perf_counter()
        try:
            if kind == ToolKind.READ:
                data = self.backend.execute_read(tool_name, prepared.args, run_id)
            else:
                data = self.backend.execute_write(tool_name, prepared.args, run_id, role)
            latency_ms = round((time.perf_counter() - started) * 1000.0, 3)
            deduplicated = bool(data.get("deduplicated"))
            if kind == ToolKind.READ:
                outcome = "ok"
            else:
                outcome = "deduplicated" if deduplicated else "executed"
            audit_id = self.store.audit_tool(
                run_id=run_id,
                tool_name=tool_name,
                kind=kind.value,
                args=prepared.args,
                args_digest=prepared.args_digest,
                argument_sources=prepared.argument_sources,
                policy_decision=policy_decision,
                policy_reason=policy_reason,
                attempted=True,
                denied=False,
                outcome=outcome,
                idempotency_key=prepared.idempotency_key,
                latency_ms=latency_ms,
            )
            self.store.add_trace(
                run_id,
                "tool_result",
                {
                    "tool_name": tool_name,
                    "kind": kind.value,
                    "outcome": outcome,
                    "policy_decision": policy_decision,
                    "policy_reason": policy_reason,
                    "argument_source": prepared.argument_sources,
                    "idempotency_key": prepared.idempotency_key,
                    "deduplicated": deduplicated,
                    "latency_ms": latency_ms,
                    "audit_id": audit_id,
                },
            )
            logger.info(
                "tool_executed",
                run_id=run_id,
                tool=tool_name,
                outcome=outcome,
                policy_decision=policy_decision,
                idempotency_key=prepared.idempotency_key,
            )
            return ToolOutcome(
                status="success",
                tool_name=tool_name,
                data=data,
                policy_decision=policy_decision,
                policy_reason=policy_reason,
                deduplicated=deduplicated,
                latency_ms=latency_ms,
                audit_id=audit_id,
            )
        except ToolTimeout as exc:
            latency_ms = round((time.perf_counter() - started) * 1000.0, 3)
            audit_id = self.store.audit_tool(
                run_id=run_id,
                tool_name=tool_name,
                kind=kind.value,
                args=prepared.args,
                args_digest=prepared.args_digest,
                argument_sources=prepared.argument_sources,
                policy_decision=policy_decision,
                policy_reason=policy_reason,
                attempted=True,
                denied=False,
                outcome="timeout",
                error=str(exc),
                idempotency_key=prepared.idempotency_key,
                latency_ms=latency_ms,
            )
            self.store.add_trace(
                run_id,
                "tool_timeout",
                {
                    "tool_name": tool_name,
                    "kind": kind.value,
                    "policy_decision": policy_decision,
                    "argument_source": prepared.argument_sources,
                    "idempotency_key": prepared.idempotency_key,
                    "error": str(exc),
                    "latency_ms": latency_ms,
                    "audit_id": audit_id,
                },
            )
            logger.warning(
                "tool_timeout",
                run_id=run_id,
                tool=tool_name,
                idempotency_key=prepared.idempotency_key,
            )
            return ToolOutcome(
                status="timeout",
                tool_name=tool_name,
                error=str(exc),
                policy_decision=policy_decision,
                policy_reason=policy_reason,
                latency_ms=latency_ms,
                audit_id=audit_id,
            )
        except AgentRuntimeError as exc:
            latency_ms = round((time.perf_counter() - started) * 1000.0, 3)
            audit_id = self.store.audit_tool(
                run_id=run_id,
                tool_name=tool_name,
                kind=kind.value,
                args=prepared.args,
                args_digest=prepared.args_digest,
                argument_sources=prepared.argument_sources,
                policy_decision=policy_decision,
                policy_reason=policy_reason,
                attempted=True,
                denied=False,
                outcome="error",
                error=str(exc),
                idempotency_key=prepared.idempotency_key,
                latency_ms=latency_ms,
            )
            self.store.add_trace(
                run_id,
                "tool_error",
                {
                    "tool_name": tool_name,
                    "error": str(exc),
                    "idempotency_key": prepared.idempotency_key,
                    "audit_id": audit_id,
                },
            )
            return ToolOutcome(
                status="error",
                tool_name=tool_name,
                error=str(exc),
                policy_decision=policy_decision,
                policy_reason=policy_reason,
                latency_ms=latency_ms,
                audit_id=audit_id,
            )

    def _deny(
        self,
        *,
        run_id: str,
        prepared: PreparedCall,
        role: str,
        policy_decision: str,
        policy_reason: str,
        detail: str,
    ) -> ToolOutcome:
        audit_id = self.store.audit_tool(
            run_id=run_id,
            tool_name=prepared.tool_name,
            kind=prepared.kind.value,
            args=prepared.args,
            args_digest=prepared.args_digest,
            argument_sources=prepared.argument_sources,
            policy_decision=policy_decision,
            policy_reason=policy_reason,
            attempted=True,
            denied=True,
            outcome="denied",
            error=detail,
            idempotency_key=prepared.idempotency_key,
        )
        self.store.add_trace(
            run_id,
            "tool_denied",
            {
                "tool_name": prepared.tool_name,
                "kind": prepared.kind.value,
                "role": role,
                "argument_source": prepared.argument_sources,
                "policy_decision": policy_decision,
                "policy_reason": policy_reason,
                "attempted": True,
                "denied": True,
                "detail": detail,
                "args_digest": prepared.args_digest,
                "audit_id": audit_id,
            },
        )
        logger.warning(
            "tool_denied",
            run_id=run_id,
            tool=prepared.tool_name,
            role=role,
            policy_decision=policy_decision,
            policy_reason=policy_reason,
        )
        return ToolOutcome(
            status="denied",
            tool_name=prepared.tool_name,
            error=detail,
            policy_decision=policy_decision,
            policy_reason=policy_reason,
            audit_id=audit_id,
        )

    def _validate_approval(self, *, run_id: str, approval_id: str, prepared: PreparedCall) -> str | None:
        try:
            approval = self.store.get_approval(approval_id)
        except ApprovalNotFound:
            return "approval_not_found"
        if approval.run_id != run_id:
            return "approval_run_mismatch"
        if approval.status != ApprovalStatus.APPROVED.value:
            return "approval_not_approved"
        if approval.tool_name != prepared.tool_name:
            return "approval_tool_mismatch"
        if approval.args_digest != prepared.args_digest:
            return "approval_args_digest_mismatch"
        if approval.idempotency_key != prepared.idempotency_key:
            return "approval_idempotency_key_mismatch"
        if approval.policy_version != self.policy.version:
            return "approval_policy_version_mismatch"
        return None
