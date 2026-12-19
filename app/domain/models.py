from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


class Budget(BaseModel):
    max_steps: int = Field(default=12, ge=1)
    max_tokens: int = Field(default=20_000, ge=1)
    max_cost_micros: int = Field(default=100_000, ge=0)
    max_duration_seconds: float = Field(default=60.0, gt=0)
    max_write_retries: int = Field(default=1, ge=0, le=3)
    max_reconcile_errors: int = Field(default=3, ge=1, le=10)


class BudgetOverrides(BaseModel):
    max_steps: int | None = Field(default=None, ge=1)
    max_tokens: int | None = Field(default=None, ge=1)
    max_cost_micros: int | None = Field(default=None, ge=0)
    max_duration_seconds: float | None = Field(default=None, gt=0)
    max_write_retries: int | None = Field(default=None, ge=0, le=3)


class FaultSpec(BaseModel):
    """Deterministic fault injected into the simulated business tool layer."""

    tool: str
    mode: Literal["timeout_after_commit", "timeout_before_commit"]
    fail_count: int = Field(default=1, ge=1, le=5)


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Literal["refund", "close_ticket"]
    user_message: str = Field(min_length=1)
    order_id: str | None = None
    ticket_id: str | None = None
    customer_id: str | None = None
    amount_cents: int | None = Field(default=None, gt=0)
    reason: str | None = None
    role: str = "refund_agent"
    faults: list[FaultSpec] = Field(default_factory=list)
    budget: BudgetOverrides | None = None


class Usage(BaseModel):
    steps: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    tokens_used: int = 0
    cost_micros: int = 0
    llm_calls: int = 0
    tool_calls: int = 0
    write_calls: int = 0
    tool_latency_ms: float = 0.0


class ToolCall(BaseModel):
    tool_name: str
    args: dict[str, Any] = Field(default_factory=dict)
    argument_sources: dict[str, str] = Field(default_factory=dict)
    kind: Literal["read", "write"] = "read"
    idempotency_key: str | None = None
    requires_approval: bool = False
    approval_id: str | None = None
    planned_step: int = 0


class Observation(BaseModel):
    step: int
    kind: str
    tool_name: str | None = None
    ok: bool = True
    summary: str = ""
    data: dict[str, Any] = Field(default_factory=dict)


class VerificationCheck(BaseModel):
    name: str
    passed: bool
    expected: Any = None
    actual: Any = None
    detail: str = ""


class VerificationResult(BaseModel):
    passed: bool
    checks: list[VerificationCheck] = Field(default_factory=list)
    failed_checks: list[str] = Field(default_factory=list)
    summary: str = ""


class RunCheckpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    state: str
    version: int = 1
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)
    started_at: float = 0.0
    finished_at: float | None = None
    user_message: str
    request: RunRequest
    budget: Budget
    usage: Usage = Field(default_factory=Usage)
    policy_version: str
    prompt_version: str
    observations: list[Observation] = Field(default_factory=list)
    pending_action: ToolCall | None = None
    unknown_call: ToolCall | None = None
    reconcile_attempts: int = 0
    reconcile_errors: int = 0
    pending_approval_id: str | None = None
    verification: VerificationResult | None = None
    terminal_reason: str | None = None
    result: dict[str, Any] = Field(default_factory=dict)
    citations: list[dict[str, Any]] = Field(default_factory=list)
    awaiting_approval: bool = False
    outcome_unknown_entered: bool = False
    approved_roles: list[str] = Field(default_factory=list)


class ApprovalRecord(BaseModel):
    approval_id: str
    run_id: str
    tool_name: str
    args: dict[str, Any]
    args_digest: str
    argument_sources: dict[str, str]
    idempotency_key: str
    policy_version: str
    prompt_version: str
    checkpoint_version: int
    budget_snapshot: dict[str, Any]
    budget_digest: str
    status: str = "PENDING"
    approver: str | None = None
    note: str = ""
    requested_at: str = Field(default_factory=utc_now)
    decided_at: str | None = None


class AgentAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["tool_call", "finish"]
    tool_name: str | None = None
    args: dict[str, Any] = Field(default_factory=dict)
    argument_sources: dict[str, str] = Field(default_factory=dict)
    summary: str = ""

    @model_validator(mode="after")
    def _tool_required(self) -> AgentAction:
        if self.type == "tool_call" and not self.tool_name:
            raise ValueError("tool_name is required for tool_call actions")
        return self


class ToolOutcome(BaseModel):
    status: Literal["success", "denied", "timeout", "error"]
    tool_name: str
    data: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    policy_decision: str | None = None
    policy_reason: str | None = None
    deduplicated: bool = False
    latency_ms: float = 0.0
    audit_id: int | None = None


class LLMUsage(BaseModel):
    prompt_tokens: int
    completion_tokens: int
    cost_micros: int
    model: str


class LLMMessage(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str


class LLMResponse(BaseModel):
    content: str
    usage: LLMUsage
    latency_ms: float
    model: str


class FaultView(BaseModel):
    mode: str
    remaining: int
