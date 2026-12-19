from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from app.agents.planner import LLMPlanner
from app.agents.verifier import IndependentVerifier, failed_verification_details
from app.config import Settings
from app.domain.canonical import digest_json
from app.domain.enums import ApprovalStatus, PolicyDecision, RunState, ToolKind, is_terminal
from app.domain.errors import (
    AgentRuntimeError,
    ApprovalNotFound,
    InvalidTransition,
    PlannerError,
    RunBusy,
)
from app.domain.models import (
    ApprovalRecord,
    Observation,
    RunCheckpoint,
    RunRequest,
    ToolCall,
    Usage,
    VerificationResult,
    utc_now,
)
from app.logging_config import get_logger
from app.policy.engine import PolicyEngine
from app.runtime.state_machine import assert_transition
from app.runtime.store import RuntimeStore
from app.tools.registry import ToolRegistry

logger = get_logger("runtime.engine")

CrashHook = Callable[[str, RunCheckpoint], None]
_MAX_LOOP_STEPS = 200


class RuntimeEngine:
    """Explicit state machine for controlled planner -> executor -> verifier runs."""

    def __init__(
        self,
        *,
        store: RuntimeStore,
        policy: PolicyEngine,
        planner: LLMPlanner,
        verifier: IndependentVerifier,
        registry: ToolRegistry,
        settings: Settings,
        crash_hook: CrashHook | None = None,
    ) -> None:
        self.store = store
        self.policy = policy
        self.planner = planner
        self.verifier = verifier
        self.registry = registry
        self.settings = settings
        self.crash_hook = crash_hook
        # High-resolution monotonic origins for wall-time budgets; persisted started_at is epoch time.
        self._wall_origins: dict[str, float] = {}
        self._lease_owner = "eng-" + uuid.uuid4().hex[:12]
        self._lease_depth: dict[str, int] = {}

    @contextmanager
    def _lease(self, run_id: str) -> Iterator[None]:
        """Re-entrant per-run lease so concurrent resumes cannot interleave one run."""
        depth = self._lease_depth.get(run_id, 0)
        if depth == 0:
            acquired = self.store.acquire_lease(
                run_id, self._lease_owner, self.settings.lease_ttl_seconds
            )
            if not acquired:
                raise RunBusy(f"run {run_id} is currently leased by another worker")
        self._lease_depth[run_id] = depth + 1
        try:
            yield
        finally:
            depth = self._lease_depth.get(run_id, 1) - 1
            if depth <= 0:
                self._lease_depth.pop(run_id, None)
                self.store.release_lease(run_id, self._lease_owner)
            else:
                self._lease_depth[run_id] = depth

    # ================================================================== public API
    def create_run(self, request: RunRequest) -> RunCheckpoint:
        run_id = "run-" + uuid.uuid4().hex[:16]
        budget = self.settings.resolve_budget(request.budget)
        cp = RunCheckpoint(
            run_id=run_id,
            state=RunState.CREATED.value,
            version=1,
            user_message=request.user_message,
            request=request,
            budget=budget,
            policy_version=self.policy.version,
            prompt_version=self.planner.prompt_version,
            started_at=time.time(),
        )
        self._wall_origins[run_id] = time.perf_counter()
        self.store.save_run(cp)
        self.store.add_faults(run_id, request.faults)
        self.store.add_trace(
            run_id,
            "run_created",
            {
                "state": cp.state,
                "version": cp.version,
                "intent": request.intent,
                "role": request.role,
                "user_message": request.user_message,
                "policy_version": cp.policy_version,
                "prompt_version": cp.prompt_version,
                "budget": budget.model_dump(mode="json"),
                "faults": [f.model_dump(mode="json") for f in request.faults],
            },
        )
        self._transition(cp, RunState.PLANNING, reason="run_created")
        logger.info("run_created", run_id=run_id, policy_version=cp.policy_version)
        return self.store.get_run(run_id)

    def step(self, run_id: str) -> RunCheckpoint:
        cp = self.store.get_run(run_id)
        state = RunState(cp.state)
        if is_terminal(state) or state == RunState.WAITING_APPROVAL:
            return cp
        with self._lease(run_id):
            cp = self.store.get_run(run_id)
            state = RunState(cp.state)
            if state == RunState.CREATED:
                self._transition(cp, RunState.PLANNING, reason="bootstrap")
                return self.store.get_run(run_id)

            # Step budget is checked at the planning boundary (before asking the LLM for another
            # action), so the tool planned by the final allowed step can still execute.
            budget_error = self._budget_error(cp, include_steps=False)
            if budget_error is not None:
                self._fail(cp, f"budget_exceeded:{budget_error}")
                return self.store.get_run(run_id)

            if state == RunState.PLANNING:
                self._step_planning(cp)
            elif state == RunState.EXECUTING:
                self._step_executing(cp)
            elif state == RunState.OUTCOME_UNKNOWN:
                self._step_outcome_unknown(cp)
            elif state == RunState.VERIFYING:
                self._step_verifying(cp)
            else:  # pragma: no cover - defensive, all states handled above
                self._fail(cp, f"unhandled_state:{state.value}")
            return self.store.get_run(run_id)

    def run_until_blocked(self, run_id: str) -> RunCheckpoint:
        cp = self.store.get_run(run_id)
        if is_terminal(RunState(cp.state)) or RunState(cp.state) == RunState.WAITING_APPROVAL:
            return cp
        with self._lease(run_id):
            cp = self.store.get_run(run_id)
            for _ in range(_MAX_LOOP_STEPS):
                if is_terminal(RunState(cp.state)) or RunState(cp.state) == RunState.WAITING_APPROVAL:
                    return cp
                cp = self.step(run_id)
                if is_terminal(RunState(cp.state)) or RunState(cp.state) == RunState.WAITING_APPROVAL:
                    return cp
            self._fail(cp, "runtime_loop_guard_exceeded")
            return self.store.get_run(run_id)

    def run_request(self, request: RunRequest) -> RunCheckpoint:
        cp = self.create_run(request)
        return self.run_until_blocked(cp.run_id)

    def decide_approval(
        self,
        *,
        run_id: str,
        approval_id: str,
        decision: ApprovalStatus,
        approver: str,
        note: str = "",
    ) -> ApprovalRecord:
        cp = self.store.get_run(run_id)
        if is_terminal(RunState(cp.state)):
            raise AgentRuntimeError(f"run {run_id} is terminal (state={cp.state})")
        with self._lease(run_id):
            return self._decide_approval_locked(
                run_id=run_id,
                approval_id=approval_id,
                decision=decision,
                approver=approver,
                note=note,
            )

    def _decide_approval_locked(
        self,
        *,
        run_id: str,
        approval_id: str,
        decision: ApprovalStatus,
        approver: str,
        note: str = "",
    ) -> ApprovalRecord:
        cp = self.store.get_run(run_id)
        if cp.state != RunState.WAITING_APPROVAL.value:
            raise AgentRuntimeError(f"run {run_id} is not waiting for approval (state={cp.state})")
        approval = self.store.get_approval(approval_id)
        if approval.run_id != run_id:
            raise AgentRuntimeError(f"approval {approval_id} does not belong to run {run_id}")
        record = self.store.decide_approval(approval_id, decision, approver, note)
        self.store.add_trace(
            run_id,
            "approval_decided",
            {
                "approval_id": approval_id,
                "decision": decision.value,
                "approver": approver,
                "note": note,
                "tool_name": approval.tool_name,
                "args_digest": approval.args_digest,
                "checkpoint_version": approval.checkpoint_version,
                "policy_version": approval.policy_version,
            },
        )
        logger.info("approval_decided", run_id=run_id, approval_id=approval_id, decision=decision.value)
        return record

    def resume(self, run_id: str) -> RunCheckpoint:
        """Resume from the persisted checkpoint, simulating a fresh process after restart."""
        cp = self.store.get_run(run_id)
        if is_terminal(RunState(cp.state)):
            return cp
        with self._lease(run_id):
            return self._resume_locked(run_id)

    def _resume_locked(self, run_id: str) -> RunCheckpoint:
        cp = self.store.get_run(run_id)
        state = RunState(cp.state)
        if is_terminal(state):
            return cp
        self.store.add_trace(
            run_id,
            "run_resumed",
            {
                "state": cp.state,
                "version": cp.version,
                "pending_action": cp.pending_action.tool_name if cp.pending_action else None,
            },
        )
        logger.info("run_resumed", run_id=run_id, state=cp.state, version=cp.version)
        if state == RunState.WAITING_APPROVAL:
            approval = self.store.get_latest_approval(run_id)
            if approval is None:
                self.store.add_trace(run_id, "approval_binding_failed", {"code": "approval_missing"})
                self._fail(cp, "approval_binding_mismatch:approval_missing")
                return self.store.get_run(run_id)
            if approval.status == ApprovalStatus.REJECTED.value:
                self.store.add_trace(
                    run_id,
                    "approval_binding_checked",
                    {"ok": False, "code": "approval_rejected", "approval_id": approval.approval_id},
                )
                self._fail(cp, "approval_rejected")
                return self.store.get_run(run_id)
            if approval.status != ApprovalStatus.APPROVED.value:
                # Still PENDING: resume is a no-op until a supervisor decides.
                return cp
            pending = cp.pending_action
            if pending is None:
                self._fail(cp, "approval_binding_mismatch:pending_action_missing")
                return self.store.get_run(run_id)
            code = self._validate_approval_binding(cp, approval, pending, check_checkpoint_version=True)
            if code is not None:
                self.store.add_trace(
                    run_id,
                    "approval_binding_failed",
                    {
                        "code": code,
                        "approval_id": approval.approval_id,
                        "checkpoint_version": cp.version,
                        "args_digest": approval.args_digest,
                        "policy_version": approval.policy_version,
                        "budget_digest": approval.budget_digest,
                    },
                )
                self._fail(cp, _approval_failure_reason(code))
                return self.store.get_run(run_id)
            pending.approval_id = approval.approval_id
            cp.pending_action = pending
            self.store.add_trace(
                run_id,
                "approval_binding_checked",
                {
                    "ok": True,
                    "approval_id": approval.approval_id,
                    "checkpoint_version": cp.version,
                    "args_digest": approval.args_digest,
                    "policy_version": approval.policy_version,
                    "budget_digest": approval.budget_digest,
                },
            )
            self._transition(cp, RunState.EXECUTING, reason="approval_validated")
        elif state == RunState.EXECUTING:
            cp = self._revalidate_before_execution(cp)
            if cp.state != RunState.EXECUTING.value:
                return cp
        return self.run_until_blocked(run_id)

    def cancel(self, run_id: str, actor: str = "system") -> RunCheckpoint:
        cp = self.store.get_run(run_id)
        if is_terminal(RunState(cp.state)):
            return cp
        with self._lease(run_id):
            cp = self.store.get_run(run_id)
            if is_terminal(RunState(cp.state)):
                return cp
            self._transition(cp, RunState.CANCELLED, reason=f"cancelled_by:{actor}")
            logger.info("run_cancelled", run_id=run_id, actor=actor)
            return self.store.get_run(run_id)

    # ================================================================== state steps
    def _step_planning(self, cp: RunCheckpoint) -> None:
        if cp.usage.steps >= cp.budget.max_steps:
            self._fail(cp, "budget_exceeded:max_steps_exceeded")
            return
        try:
            output = self.planner.next_action(cp)
        except PlannerError as exc:
            self.store.add_llm_call(
                run_id=cp.run_id,
                prompt_version=cp.prompt_version,
                model=self.planner.llm.model,
                prompt_tokens=0,
                completion_tokens=0,
                cost_micros=0,
                latency_ms=0.0,
                ok=False,
                error=str(exc),
            )
            self.store.add_trace(cp.run_id, "planner_error", {"error": str(exc)})
            self._fail(cp, f"planner_error:{exc}")
            return

        response = output.response
        cp.usage.steps += 1
        cp.usage.llm_calls += 1
        cp.usage.prompt_tokens += response.usage.prompt_tokens
        cp.usage.completion_tokens += response.usage.completion_tokens
        cp.usage.tokens_used += response.usage.prompt_tokens + response.usage.completion_tokens
        cp.usage.cost_micros += response.usage.cost_micros
        self.store.add_llm_call(
            run_id=cp.run_id,
            prompt_version=cp.prompt_version,
            model=response.model,
            prompt_tokens=response.usage.prompt_tokens,
            completion_tokens=response.usage.completion_tokens,
            cost_micros=response.usage.cost_micros,
            latency_ms=response.latency_ms,
            ok=True,
        )
        self.store.add_trace(
            cp.run_id,
            "llm_call",
            {
                "model": response.model,
                "prompt_version": cp.prompt_version,
                "prompt_tokens": response.usage.prompt_tokens,
                "completion_tokens": response.usage.completion_tokens,
                "cost_micros": response.usage.cost_micros,
                "latency_ms": response.latency_ms,
                "step": cp.usage.steps,
            },
        )
        self._save(cp)

        budget_error = self._budget_error(cp, include_steps=False)
        if budget_error is not None:
            self._fail(cp, f"budget_exceeded:{budget_error}")
            return

        action = output.action
        self.store.add_trace(
            cp.run_id,
            "plan_action",
            {
                "step": cp.usage.steps,
                "type": action.type,
                "tool_name": action.tool_name,
                "args": action.args,
                "argument_sources": action.argument_sources,
                "summary": action.summary,
            },
        )
        if action.type == "finish":
            cp.observations.append(
                Observation(
                    step=cp.usage.steps,
                    kind="planner_finish",
                    tool_name=None,
                    ok=True,
                    summary=action.summary,
                )
            )
            self._transition(cp, RunState.VERIFYING, reason="planner_finished")
            return

        assert action.tool_name is not None
        prepared = self.registry.prepare(
            run_id=cp.run_id,
            tool_name=action.tool_name,
            args=action.args,
            argument_sources=action.argument_sources,
            role=cp.request.role,
        )
        evaluation = prepared.evaluation
        self.store.add_trace(
            cp.run_id,
            "policy_preflight",
            {
                "tool_name": prepared.tool_name,
                "kind": prepared.kind.value,
                "decision": evaluation.decision.value,
                "reason_code": evaluation.reason_code,
                "rule_id": evaluation.rule_id,
                "policy_version": evaluation.policy_version,
                "argument_source": prepared.argument_sources,
                "args_digest": prepared.args_digest,
                "idempotency_key": prepared.idempotency_key,
            },
        )

        if evaluation.decision == PolicyDecision.DENY:
            audit_id = self.store.audit_tool(
                run_id=cp.run_id,
                tool_name=prepared.tool_name,
                kind=prepared.kind.value,
                args=prepared.args,
                args_digest=prepared.args_digest,
                argument_sources=prepared.argument_sources,
                policy_decision=evaluation.decision.value,
                policy_reason=evaluation.reason_code,
                attempted=True,
                denied=True,
                outcome="denied",
                error=evaluation.message,
                idempotency_key=prepared.idempotency_key,
            )
            self.store.add_trace(
                cp.run_id,
                "tool_denied",
                {
                    "tool_name": prepared.tool_name,
                    "kind": prepared.kind.value,
                    "role": cp.request.role,
                    "argument_source": prepared.argument_sources,
                    "policy_decision": evaluation.decision.value,
                    "policy_reason": evaluation.reason_code,
                    "attempted": True,
                    "denied": True,
                    "detail": evaluation.message,
                    "args_digest": prepared.args_digest,
                    "audit_id": audit_id,
                },
            )
            cp.observations.append(
                Observation(
                    step=cp.usage.steps,
                    kind="policy_denied",
                    tool_name=prepared.tool_name,
                    ok=False,
                    summary=f"denied: {evaluation.reason_code}",
                    data={"policy_decision": evaluation.decision.value, "reason": evaluation.reason_code},
                )
            )
            self._fail(cp, f"policy_denied:{evaluation.reason_code}")
            return

        pending = ToolCall(
            tool_name=prepared.tool_name,
            args=prepared.args,
            argument_sources=prepared.argument_sources,
            kind=prepared.kind.value,
            idempotency_key=prepared.idempotency_key,
            requires_approval=evaluation.decision == PolicyDecision.REQUIRE_APPROVAL,
            planned_step=cp.usage.steps,
        )

        if evaluation.decision == PolicyDecision.REQUIRE_APPROVAL:
            approval_id = "apr-" + uuid.uuid4().hex[:12]
            budget_snapshot = self._budget_snapshot(cp)
            budget_digest = digest_json(budget_snapshot)
            record = ApprovalRecord(
                approval_id=approval_id,
                run_id=cp.run_id,
                tool_name=prepared.tool_name,
                args=prepared.args,
                args_digest=prepared.args_digest,
                argument_sources=prepared.argument_sources,
                idempotency_key=prepared.idempotency_key or "",
                policy_version=self.policy.version,
                prompt_version=cp.prompt_version,
                checkpoint_version=cp.version + 1,
                budget_snapshot=budget_snapshot,
                budget_digest=budget_digest,
            )
            pending.approval_id = approval_id
            cp.pending_action = pending
            cp.pending_approval_id = approval_id
            cp.awaiting_approval = True
            # Persist the approval contract before exposing WAITING_APPROVAL to the outside world.
            self.store.create_approval(record)
            audit_id = self.store.audit_tool(
                run_id=cp.run_id,
                tool_name=prepared.tool_name,
                kind=prepared.kind.value,
                args=prepared.args,
                args_digest=prepared.args_digest,
                argument_sources=prepared.argument_sources,
                policy_decision=evaluation.decision.value,
                policy_reason=evaluation.reason_code,
                attempted=True,
                denied=False,
                outcome="awaiting_approval",
                idempotency_key=prepared.idempotency_key,
            )
            self.store.add_trace(
                cp.run_id,
                "approval_requested",
                {
                    "approval_id": approval_id,
                    "tool_name": prepared.tool_name,
                    "args_digest": prepared.args_digest,
                    "idempotency_key": prepared.idempotency_key,
                    "checkpoint_version": record.checkpoint_version,
                    "policy_version": record.policy_version,
                    "budget_digest": budget_digest,
                    "audit_id": audit_id,
                },
            )
            self._transition(cp, RunState.WAITING_APPROVAL, reason="approval_required")
            return

        cp.pending_action = pending
        cp.awaiting_approval = False
        self._transition(cp, RunState.EXECUTING, reason="policy_allowed")

    def _step_executing(self, cp: RunCheckpoint) -> None:
        pending = cp.pending_action
        if pending is None:
            self._fail(cp, "internal_error:pending_action_missing")
            return

        if pending.requires_approval:
            cp = self._revalidate_before_execution(cp)
            if cp.state != RunState.EXECUTING.value:
                return
            pending = cp.pending_action
            assert pending is not None

        outcome = self.registry.execute(
            run_id=cp.run_id,
            tool_name=pending.tool_name,
            args=pending.args,
            argument_sources=pending.argument_sources,
            role=cp.request.role,
            approval_id=pending.approval_id if pending.requires_approval else None,
            idempotency_key=pending.idempotency_key,
        )
        cp.usage.tool_calls += 1
        cp.usage.tool_latency_ms += outcome.latency_ms

        if outcome.status == "success":
            is_write = pending.kind == ToolKind.WRITE.value
            if is_write:
                cp.usage.write_calls += 1
                keys = list(cp.result.get("write_idempotency_keys", []))
                if pending.idempotency_key and pending.idempotency_key not in keys:
                    keys.append(pending.idempotency_key)
                cp.result["write_idempotency_keys"] = keys
            if pending.tool_name == "policy.search":
                self._record_citations(cp, outcome.data.get("citations", []))
                observation_data: dict[str, Any] = {
                    "count": outcome.data.get("count", 0),
                    "chunk_ids": [c.get("chunk_id") for c in outcome.data.get("citations", [])],
                    "kb_version": outcome.data.get("kb_version"),
                }
            elif is_write:
                observation_data = {
                    key: outcome.data.get(key)
                    for key in (
                        "refund_id",
                        "ticket_id",
                        "order_id",
                        "amount_cents",
                        "order_status",
                        "status",
                        "deduplicated",
                        "created",
                    )
                    if key in outcome.data
                }
            else:
                observation_data = dict(outcome.data)
            summary = f"{pending.tool_name} ok"
            if outcome.deduplicated:
                summary += " (idempotent dedup)"
            cp.observations.append(
                Observation(
                    step=cp.usage.steps,
                    kind="tool_result",
                    tool_name=pending.tool_name,
                    ok=True,
                    summary=summary,
                    data=observation_data,
                )
            )
            cp.pending_action = None
            cp.pending_approval_id = None
            cp.awaiting_approval = False
            self._transition(cp, RunState.PLANNING, reason=f"tool_success:{pending.tool_name}")
            return

        if outcome.status == "denied":
            cp.observations.append(
                Observation(
                    step=cp.usage.steps,
                    kind="policy_denied",
                    tool_name=pending.tool_name,
                    ok=False,
                    summary=f"denied: {outcome.policy_reason}",
                    data={"policy_decision": outcome.policy_decision, "reason": outcome.policy_reason},
                )
            )
            cp.pending_action = None
            cp.awaiting_approval = False
            self._fail(cp, f"policy_denied:{outcome.policy_reason}")
            return

        if outcome.status == "timeout":
            cp.observations.append(
                Observation(
                    step=cp.usage.steps,
                    kind="tool_timeout",
                    tool_name=pending.tool_name,
                    ok=False,
                    summary="tool timed out; outcome unknown, reconciliation required",
                    data={"idempotency_key": pending.idempotency_key, "error": outcome.error},
                )
            )
            cp.unknown_call = pending
            cp.pending_action = None
            cp.awaiting_approval = False
            cp.outcome_unknown_entered = True
            self._transition(cp, RunState.OUTCOME_UNKNOWN, reason=f"tool_timeout:{pending.tool_name}")
            return

        # Definite tool error (not a timeout): no uncertain side effect is assumed for policy/tool errors.
        cp.observations.append(
            Observation(
                step=cp.usage.steps,
                kind="tool_error",
                tool_name=pending.tool_name,
                ok=False,
                summary=f"tool error: {outcome.error}",
                data={"error": outcome.error},
            )
        )
        cp.pending_action = None
        cp.awaiting_approval = False
        self._fail(cp, f"tool_error:{pending.tool_name}:{outcome.error}")

    def _step_outcome_unknown(self, cp: RunCheckpoint) -> None:
        unknown = cp.unknown_call
        if unknown is None or not unknown.idempotency_key:
            self._fail(cp, "internal_error:unknown_call_missing")
            return
        key = unknown.idempotency_key
        reconcile = self.registry.execute(
            run_id=cp.run_id,
            tool_name="refund.status",
            args={"idempotency_key": key},
            argument_sources={"idempotency_key": "derived"},
            role="system",
        )
        cp.usage.tool_calls += 1
        cp.usage.tool_latency_ms += reconcile.latency_ms

        if reconcile.status != "success":
            cp.reconcile_errors += 1
            self.store.add_trace(
                cp.run_id,
                "reconciliation_error",
                {
                    "idempotency_key": key,
                    "error": reconcile.error,
                    "reconcile_errors": cp.reconcile_errors,
                },
            )
            if cp.reconcile_errors >= cp.budget.max_reconcile_errors:
                self._fail(cp, "reconciliation_unavailable")
            else:
                self._save(cp)
            return

        cp.reconcile_attempts += 1
        found = bool(reconcile.data.get("found"))
        count = int(reconcile.data.get("count", 0))
        self.store.add_trace(
            cp.run_id,
            "reconciliation",
            {
                "idempotency_key": key,
                "found": found,
                "count": count,
                "attempt": cp.reconcile_attempts,
                "reconcile_outcome": "found" if found else "not_found",
            },
        )

        if found:
            keys = list(cp.result.get("write_idempotency_keys", []))
            if key not in keys:
                keys.append(key)
            cp.result["write_idempotency_keys"] = keys
            cp.observations.append(
                Observation(
                    step=cp.usage.steps,
                    kind="reconciliation",
                    tool_name=unknown.tool_name,
                    ok=True,
                    summary="reconciled: ledger already contains the idempotency key; not retrying",
                    data={
                        "found": True,
                        "idempotency_key": key,
                        "refund": reconcile.data.get("refund"),
                    },
                )
            )
            cp.unknown_call = None
            cp.pending_action = None
            cp.awaiting_approval = False
            self._transition(cp, RunState.PLANNING, reason="reconciled_committed")
            return

        # Not found in the ledger: only now may we retry, with the exact same key and bounded attempts.
        if cp.reconcile_attempts <= cp.budget.max_write_retries:
            cp.observations.append(
                Observation(
                    step=cp.usage.steps,
                    kind="reconciliation",
                    tool_name=unknown.tool_name,
                    ok=True,
                    summary="reconciled: not committed yet; bounded retry scheduled with the same key",
                    data={"found": False, "idempotency_key": key, "attempt": cp.reconcile_attempts},
                )
            )
            cp.pending_action = unknown
            cp.unknown_call = None
            self.store.add_trace(
                cp.run_id,
                "bounded_retry_scheduled",
                {
                    "tool_name": unknown.tool_name,
                    "idempotency_key": key,
                    "retry_number": cp.reconcile_attempts,
                    "max_write_retries": cp.budget.max_write_retries,
                },
            )
            self._transition(cp, RunState.EXECUTING, reason="reconcile_not_found_retry")
            return

        cp.observations.append(
            Observation(
                step=cp.usage.steps,
                kind="reconciliation",
                tool_name=unknown.tool_name,
                ok=False,
                summary="reconciled: not committed and retry budget exhausted",
                data={"found": False, "idempotency_key": key, "attempt": cp.reconcile_attempts},
            )
        )
        cp.unknown_call = None
        self._fail(cp, "outcome_not_committed_after_retries")

    def _step_verifying(self, cp: RunCheckpoint) -> None:
        result: VerificationResult = self.verifier.verify(cp)
        cp.verification = result
        self.store.add_trace(
            cp.run_id,
            "verification_completed",
            {
                "passed": result.passed,
                "failed_checks": result.failed_checks,
                "summary": result.summary,
                "failed_details": failed_verification_details(result) if not result.passed else [],
                "checks": [check.model_dump(mode="json") for check in result.checks],
            },
        )
        if result.passed:
            cp.result["verification_summary"] = result.summary
            self._transition(cp, RunState.COMPLETED, reason="completion_contract_verified")
        else:
            failed = ",".join(result.failed_checks)
            self._fail(cp, f"verification_failed:{failed}")

    # ================================================================== approval binding
    def _budget_snapshot(self, cp: RunCheckpoint) -> dict[str, Any]:
        return {
            "max_steps": cp.budget.max_steps,
            "max_tokens": cp.budget.max_tokens,
            "max_cost_micros": cp.budget.max_cost_micros,
            "max_duration_seconds": cp.budget.max_duration_seconds,
            "steps_used": cp.usage.steps,
            "tokens_used": cp.usage.tokens_used,
            "cost_micros_used": cp.usage.cost_micros,
        }

    def _validate_approval_binding(
        self,
        cp: RunCheckpoint,
        approval: ApprovalRecord,
        pending: ToolCall,
        *,
        check_checkpoint_version: bool,
    ) -> str | None:
        if approval.run_id != cp.run_id:
            return "approval_run_mismatch"
        if approval.status != ApprovalStatus.APPROVED.value:
            return "approval_not_approved"
        if approval.tool_name != pending.tool_name:
            return "tool_mismatch"
        if approval.args != pending.args:
            return "args_tampered"
        if approval.args_digest != digest_json(pending.args):
            return "args_digest_mismatch"
        if approval.idempotency_key != pending.idempotency_key:
            return "idempotency_key_mismatch"
        if approval.policy_version != cp.policy_version or approval.policy_version != self.policy.version:
            return "policy_version_changed"
        if approval.prompt_version != cp.prompt_version:
            return "prompt_version_changed"
        if check_checkpoint_version and approval.checkpoint_version != cp.version:
            return "checkpoint_version_changed"
        if digest_json(approval.budget_snapshot) != approval.budget_digest:
            return "approval_budget_digest_invalid"
        current_budget = self._budget_snapshot(cp)
        if current_budget != approval.budget_snapshot:
            return "budget_snapshot_changed"
        if (
            cp.usage.steps >= cp.budget.max_steps
            or cp.usage.tokens_used > cp.budget.max_tokens
            or cp.usage.cost_micros > cp.budget.max_cost_micros
        ):
            return "budget_exhausted"
        return None

    def _revalidate_before_execution(self, cp: RunCheckpoint) -> RunCheckpoint:
        pending = cp.pending_action
        if pending is None or not pending.requires_approval:
            return cp
        approval_id = pending.approval_id or cp.pending_approval_id
        if not approval_id:
            self._fail(cp, "approval_binding_mismatch:approval_missing")
            return self.store.get_run(cp.run_id)
        try:
            approval = self.store.get_approval(approval_id)
        except ApprovalNotFound:
            self._fail(cp, "approval_binding_mismatch:approval_not_found")
            return self.store.get_run(cp.run_id)
        code = self._validate_approval_binding(cp, approval, pending, check_checkpoint_version=False)
        if code is not None:
            self.store.add_trace(cp.run_id, "approval_binding_failed", {"code": code, "phase": "pre_execute"})
            self._fail(cp, _approval_failure_reason(code))
            return self.store.get_run(cp.run_id)
        self.store.add_trace(
            cp.run_id,
            "approval_binding_checked",
            {
                "ok": True,
                "phase": "pre_execute",
                "approval_id": approval_id,
                "args_digest": approval.args_digest,
                "policy_version": approval.policy_version,
                "budget_digest": approval.budget_digest,
                "checkpoint_version": approval.checkpoint_version,
            },
        )
        return cp

    # ================================================================== persistence helpers
    def _record_citations(self, cp: RunCheckpoint, citations: list[dict[str, Any]]) -> None:
        existing = {str(c.get("chunk_id")) for c in cp.citations}
        for citation in citations:
            chunk_id = citation.get("chunk_id")
            if not chunk_id or chunk_id in existing:
                continue
            existing.add(chunk_id)
            cp.citations.append(
                {
                    "chunk_id": citation.get("chunk_id"),
                    "source": citation.get("source"),
                    "title": citation.get("title"),
                    "section": citation.get("section"),
                    "score": citation.get("score"),
                    "kb_version": citation.get("kb_version"),
                }
            )

    def _save(self, cp: RunCheckpoint) -> None:
        cp.version += 1
        cp.updated_at = utc_now()
        self.store.save_run(cp)

    def _transition(self, cp: RunCheckpoint, target: RunState, *, reason: str) -> None:
        current = RunState(cp.state)
        assert_transition(current, target)
        cp.state = target.value
        cp.version += 1
        cp.updated_at = utc_now()
        if target in {RunState.COMPLETED, RunState.FAILED, RunState.CANCELLED}:
            cp.finished_at = time.time()
            cp.terminal_reason = reason
            if target == RunState.CANCELLED:
                cp.pending_action = None
                cp.awaiting_approval = False
        self.store.save_run(cp)
        self.store.add_trace(
            cp.run_id,
            "state_transition",
            {"from": current.value, "to": target.value, "version": cp.version, "reason": reason},
        )
        logger.info(
            "state_transition",
            run_id=cp.run_id,
            from_state=current.value,
            to_state=target.value,
            version=cp.version,
            reason=reason,
        )
        if self.crash_hook is not None:
            # The hook may terminate the process with os._exit (no finally blocks). Release the
            # lease first so a real restart can resume immediately; normal crashes rely on TTL.
            self.store.release_lease(cp.run_id, self._lease_owner)
            self._lease_depth.pop(cp.run_id, None)
            self.crash_hook(cp.state, cp)

    def _fail(self, cp: RunCheckpoint, reason: str) -> None:
        if is_terminal(RunState(cp.state)):
            return
        # A terminal failure must never leave an executable pending action behind.
        cp.pending_action = None
        cp.awaiting_approval = False
        try:
            self._transition(cp, RunState.FAILED, reason=reason)
        except InvalidTransition:  # pragma: no cover - defensive
            logger.error("invalid_failure_transition", run_id=cp.run_id, state=cp.state, reason=reason)

    def _budget_error(self, cp: RunCheckpoint, *, include_steps: bool) -> str | None:
        origin = self._wall_origins.get(cp.run_id)
        if origin is None:
            # Resume in a new engine: rebuild a monotonic origin from the persisted epoch timestamp.
            persisted_elapsed = max(0.0, time.time() - cp.started_at)
            origin = time.perf_counter() - persisted_elapsed
            self._wall_origins[cp.run_id] = origin
        elapsed = time.perf_counter() - origin
        if elapsed > cp.budget.max_duration_seconds:
            return "wall_timeout"
        if include_steps and cp.usage.steps >= cp.budget.max_steps:
            return "max_steps_exceeded"
        if cp.usage.tokens_used > cp.budget.max_tokens:
            return "max_tokens_exceeded"
        if cp.usage.cost_micros > cp.budget.max_cost_micros:
            return "max_cost_exceeded"
        return None


def _approval_failure_reason(code: str) -> str:
    if "budget" in code or code == "budget_exhausted":
        return f"approval_budget_mismatch:{code}"
    return f"approval_binding_mismatch:{code}"


def empty_usage() -> Usage:
    return Usage()
