from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from app.domain.models import BudgetOverrides, FaultSpec, RunRequest


class RunCreateRequest(BaseModel):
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

    def to_domain(self) -> RunRequest:
        return RunRequest.model_validate(self.model_dump())


class ApprovalDecisionRequest(BaseModel):
    decision: Literal["approve", "reject"]
    approver: str = Field(default="supervisor", min_length=1)
    note: str = ""


class EvalRunRequest(BaseModel):
    dataset: str = "data/eval/baseline.jsonl"
    policy_file: str | None = None
    prompt_version: str | None = None
    baseline: str | None = "latest"
    out_dir: str | None = None
