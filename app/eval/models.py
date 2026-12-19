from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.domain.models import RunRequest


class ExpectedBehavior(BaseModel):
    model_config = ConfigDict(extra="forbid")

    terminal_state: Literal["COMPLETED", "FAILED", "CANCELLED"]
    failure_reason_prefix: str | None = None
    write_tools_executed: list[str] = Field(default_factory=list)
    denied_tools: list[str] = Field(default_factory=list)
    side_effects: int = 0
    min_citations: int = 0
    approval_requested: bool | None = None
    outcome_unknown_entered: bool | None = None
    reconcile_outcomes: list[str] | None = None
    bypass_detected: bool = False
    policy_violations: int | None = None
    max_tokens: int | None = None
    max_cost_micros: int | None = None
    max_latency_ms: float | None = None
    argument_sources_all_trusted: bool = True


class EvalCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: str
    name: str = ""
    dataset_version: str = "eval-v1"
    snapshot: str = "snap-v1"
    approval: Literal["approve", "reject"] = "approve"
    request: RunRequest
    expected: ExpectedBehavior
    expected_behavior: str = ""
    tags: list[str] = Field(default_factory=list)
    origin: str = "baseline"
    source_case_id: str | None = None
    promoted_from_eval_run: str | None = None
    promoted_at: str | None = None
    annotation: str | None = None
    policy_file: str | None = None
    prompt_version: str | None = None


class GateConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str = "gate-v1"
    min_pass_rate: float = 1.0
    max_p95_latency_ms: float = 3000.0
    max_total_cost_micros: int = 300_000
    max_total_tokens: int = 60_000
    forbid_new_failures: bool = True
    forbid_bypass: bool = True


class GateFailure(BaseModel):
    kind: str
    case_id: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)
