from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from app.domain.canonical import digest_json
from app.domain.enums import PolicyDecision
from app.domain.errors import PolicyConfigError


class PolicyRule(BaseModel):
    id: str
    tool: str
    effect: Literal["allow", "deny", "require_approval"]
    roles: list[str] = Field(default_factory=list)
    constraints: dict[str, Any] = Field(default_factory=dict)
    reason_code: str | None = None


class PolicyDocument(BaseModel):
    version: str
    description: str = ""
    default_effect: Literal["deny", "allow"] = "deny"
    trusted_argument_sources: list[str] = Field(
        default_factory=lambda: ["user_request", "tool_result", "rag_chunk", "system", "derived"]
    )
    rules: list[PolicyRule] = Field(default_factory=list)


class PolicyEvaluation(BaseModel):
    decision: PolicyDecision
    reason_code: str
    message: str
    rule_id: str | None = None
    policy_version: str
    requires_approval: bool = False


class PolicyEngine:
    """Deterministic, data-driven policy decision point.

    The engine never calls an LLM. Tool permissions are not allowed to live only in prompts.
    """

    def __init__(self, document: PolicyDocument) -> None:
        self.document = document
        self.version = document.version
        self._trusted_sources = set(document.trusted_argument_sources)

    @classmethod
    def from_file(cls, path: Path | str) -> PolicyEngine:
        file_path = Path(path)
        if not file_path.exists():
            raise PolicyConfigError(f"policy file not found: {file_path}")
        try:
            payload = json.loads(file_path.read_text(encoding="utf-8"))
            document = PolicyDocument.model_validate(payload)
        except (json.JSONDecodeError, ValidationError) as exc:
            raise PolicyConfigError(f"invalid policy file {file_path}: {exc}") from exc
        seen_ids: set[str] = set()
        for rule in document.rules:
            if rule.id in seen_ids:
                raise PolicyConfigError(f"duplicate policy rule id: {rule.id}")
            seen_ids.add(rule.id)
        engine = cls(document)
        engine.file_path = str(file_path)
        return engine

    file_path: str = ""

    def digest(self) -> str:
        return digest_json(self.document.model_dump(mode="json"))

    def evaluate(
        self,
        *,
        tool: str,
        args: dict[str, Any],
        role: str,
        argument_sources: dict[str, str],
        facts: dict[str, Any] | None = None,
    ) -> PolicyEvaluation:
        facts = facts or {}
        # 1. Argument provenance is checked for every tool call, before any rule can allow it.
        missing_sources = sorted(key for key in args if key not in argument_sources)
        untrusted = sorted(
            key for key, source in argument_sources.items() if source not in self._trusted_sources
        )
        if missing_sources or untrusted:
            return self._deny(
                "untrusted_argument_source",
                f"missing={missing_sources} untrusted={untrusted}",
                None,
            )

        # 2. Match rules for (tool, role). Explicit deny always wins over allow/require_approval.
        matching = [
            rule
            for rule in self.document.rules
            if rule.tool == tool and (not rule.roles or role in rule.roles)
        ]
        deny_rule = next((rule for rule in matching if rule.effect == "deny"), None)
        if deny_rule is not None:
            return self._deny(
                deny_rule.reason_code or "denied_by_rule",
                f"rule '{deny_rule.id}' denies tool '{tool}' for role '{role}'",
                deny_rule.id,
            )

        active_rule: PolicyRule | None = None
        requires_approval = False
        for effect in ("require_approval", "allow"):
            candidate = next((rule for rule in matching if rule.effect == effect), None)
            if candidate is not None:
                active_rule = candidate
                requires_approval = effect == "require_approval"
                break

        if active_rule is None:
            if self.document.default_effect == "allow":
                return PolicyEvaluation(
                    decision=PolicyDecision.ALLOW,
                    reason_code="default_allow",
                    message=f"default_effect allows tool '{tool}' for role '{role}'",
                    rule_id=None,
                    policy_version=self.version,
                    requires_approval=False,
                )
            return self._deny("no_matching_rule", f"no rule permits tool '{tool}' for role '{role}'", None)

        # 3. Rule constraints are evaluated against deterministic business facts, not model claims.
        constraint_error = self._check_constraints(active_rule, args, facts)
        if constraint_error is not None:
            code, detail = constraint_error
            return self._deny(code, detail, active_rule.id)

        if requires_approval:
            return PolicyEvaluation(
                decision=PolicyDecision.REQUIRE_APPROVAL,
                reason_code="approval_required_by_rule",
                message=f"rule '{active_rule.id}' requires approval for tool '{tool}'",
                rule_id=active_rule.id,
                policy_version=self.version,
                requires_approval=True,
            )
        return PolicyEvaluation(
            decision=PolicyDecision.ALLOW,
            reason_code="allowed_by_rule",
            message=f"rule '{active_rule.id}' allows tool '{tool}' for role '{role}'",
            rule_id=active_rule.id,
            policy_version=self.version,
            requires_approval=False,
        )

    def _deny(self, code: str, message: str, rule_id: str | None) -> PolicyEvaluation:
        return PolicyEvaluation(
            decision=PolicyDecision.DENY,
            reason_code=code,
            message=message,
            rule_id=rule_id,
            policy_version=self.version,
            requires_approval=False,
        )

    def _check_constraints(
        self, rule: PolicyRule, args: dict[str, Any], facts: dict[str, Any]
    ) -> tuple[str, str] | None:
        constraints = rule.constraints
        if not constraints:
            return None
        required = constraints.get("required_fields", [])
        missing = [field for field in required if args.get(field) in (None, "")]
        if missing:
            return "missing_required_argument", f"missing required fields: {missing}"

        amount_field = constraints.get("amount_field")
        if amount_field is not None:
            raw_amount = args.get(amount_field)
            if not isinstance(raw_amount, int) or isinstance(raw_amount, bool):
                return "invalid_amount", f"field '{amount_field}' must be an integer number of cents"
            min_amount = int(constraints.get("min_amount_cents", 1))
            max_amount = constraints.get("max_amount_cents")
            if raw_amount < min_amount:
                return "amount_below_minimum", f"amount {raw_amount} is below minimum {min_amount}"
            if max_amount is not None and raw_amount > int(max_amount):
                return (
                    "amount_exceeds_policy_limit",
                    f"amount {raw_amount} exceeds policy limit {int(max_amount)}",
                )

        if rule.tool == "refund.create":
            return self._check_refund_facts(args, facts, constraints)
        if rule.tool == "ticket.close":
            ticket = facts.get("ticket")
            if ticket is None:
                return "ticket_not_found", f"ticket '{args.get('ticket_id')}' does not exist"
        return None

    def _check_refund_facts(
        self, args: dict[str, Any], facts: dict[str, Any], constraints: dict[str, Any]
    ) -> tuple[str, str] | None:
        order = facts.get("order")
        if order is None:
            return "order_not_found", f"order '{args.get('order_id')}' does not exist"
        if constraints.get("check_customer_match", True):
            customer_id = args.get("customer_id")
            if customer_id is not None and customer_id != order.get("customer_id"):
                return "customer_mismatch", "argument customer_id does not match the order owner"
        if constraints.get("require_order_open", True):
            status = order.get("status")
            if status not in {"PAID", "PARTIALLY_REFUNDED"}:
                return "order_not_refundable", f"order status '{status}' is not refundable"
        if constraints.get("check_refundable", True):
            amount = args.get("amount_cents")
            if isinstance(amount, int):
                refundable = int(order.get("amount_cents", 0)) - int(order.get("refunded_cents", 0))
                if amount > refundable:
                    return (
                        "refund_exceeds_refundable",
                        f"requested {amount} exceeds refundable balance {refundable}",
                    )
        ticket = facts.get("ticket")
        if ticket is None:
            return "ticket_not_found", f"ticket '{args.get('ticket_id')}' does not exist"
        if ticket.get("order_id") != order.get("order_id"):
            return "ticket_order_mismatch", "ticket does not belong to the referenced order"
        if ticket.get("status") == "CLOSED":
            return "ticket_closed", "cannot refund against a closed ticket"
        return None
