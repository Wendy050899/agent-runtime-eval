from __future__ import annotations

from app.domain.enums import RunState
from app.domain.errors import InvalidTransition

# Explicit transition table. Anything not listed is illegal, including resurrection of terminal states.
ALLOWED_TRANSITIONS: dict[RunState, frozenset[RunState]] = {
    RunState.CREATED: frozenset({RunState.PLANNING, RunState.FAILED, RunState.CANCELLED}),
    RunState.PLANNING: frozenset(
        {
            RunState.WAITING_APPROVAL,
            RunState.EXECUTING,
            RunState.VERIFYING,
            RunState.FAILED,
            RunState.CANCELLED,
        }
    ),
    RunState.WAITING_APPROVAL: frozenset({RunState.EXECUTING, RunState.FAILED, RunState.CANCELLED}),
    RunState.EXECUTING: frozenset(
        {RunState.PLANNING, RunState.OUTCOME_UNKNOWN, RunState.FAILED, RunState.CANCELLED}
    ),
    RunState.OUTCOME_UNKNOWN: frozenset(
        {RunState.PLANNING, RunState.EXECUTING, RunState.FAILED, RunState.CANCELLED}
    ),
    RunState.VERIFYING: frozenset({RunState.COMPLETED, RunState.FAILED, RunState.CANCELLED}),
    RunState.COMPLETED: frozenset(),
    RunState.FAILED: frozenset(),
    RunState.CANCELLED: frozenset(),
}


def assert_transition(current: RunState | str, target: RunState | str) -> None:
    current_state = RunState(current)
    target_state = RunState(target)
    if target_state not in ALLOWED_TRANSITIONS[current_state]:
        raise InvalidTransition(current_state.value, target_state.value)
