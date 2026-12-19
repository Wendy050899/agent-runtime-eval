from __future__ import annotations


class AgentRuntimeError(Exception):
    """Base class for domain errors."""


class InvalidTransition(AgentRuntimeError):
    def __init__(self, current: str, target: str) -> None:
        super().__init__(f"illegal state transition: {current} -> {target}")
        self.current = current
        self.target = target


class ToolDenied(AgentRuntimeError):
    def __init__(self, tool: str, reason: str) -> None:
        super().__init__(f"tool '{tool}' denied: {reason}")
        self.tool = tool
        self.reason = reason


class ToolTimeout(AgentRuntimeError):
    """The tool call may or may not have committed a side effect."""


class ToolExecutionError(AgentRuntimeError):
    pass


class ApprovalMismatch(AgentRuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"approval binding mismatch: {code} {detail}".strip())
        self.code = code
        self.detail = detail


class BudgetExceeded(AgentRuntimeError):
    pass


class PlannerError(AgentRuntimeError):
    pass


class RunNotFound(AgentRuntimeError):
    pass


class ApprovalNotFound(AgentRuntimeError):
    pass


class PolicyConfigError(AgentRuntimeError):
    pass


class RunBusy(AgentRuntimeError):
    """Another process currently holds the run lease."""
