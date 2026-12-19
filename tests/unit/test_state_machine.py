from __future__ import annotations

import pytest

from app.domain.enums import RunState, is_terminal
from app.domain.errors import InvalidTransition
from app.runtime.state_machine import ALLOWED_TRANSITIONS, assert_transition

ALLOWED = [
    (RunState.CREATED, RunState.PLANNING),
    (RunState.CREATED, RunState.FAILED),
    (RunState.CREATED, RunState.CANCELLED),
    (RunState.PLANNING, RunState.WAITING_APPROVAL),
    (RunState.PLANNING, RunState.EXECUTING),
    (RunState.PLANNING, RunState.VERIFYING),
    (RunState.PLANNING, RunState.FAILED),
    (RunState.PLANNING, RunState.CANCELLED),
    (RunState.WAITING_APPROVAL, RunState.EXECUTING),
    (RunState.WAITING_APPROVAL, RunState.FAILED),
    (RunState.WAITING_APPROVAL, RunState.CANCELLED),
    (RunState.EXECUTING, RunState.PLANNING),
    (RunState.EXECUTING, RunState.OUTCOME_UNKNOWN),
    (RunState.EXECUTING, RunState.FAILED),
    (RunState.EXECUTING, RunState.CANCELLED),
    (RunState.OUTCOME_UNKNOWN, RunState.PLANNING),
    (RunState.OUTCOME_UNKNOWN, RunState.EXECUTING),
    (RunState.OUTCOME_UNKNOWN, RunState.FAILED),
    (RunState.OUTCOME_UNKNOWN, RunState.CANCELLED),
    (RunState.VERIFYING, RunState.COMPLETED),
    (RunState.VERIFYING, RunState.FAILED),
    (RunState.VERIFYING, RunState.CANCELLED),
]

FORBIDDEN = [
    (RunState.COMPLETED, RunState.PLANNING),
    (RunState.COMPLETED, RunState.FAILED),
    (RunState.FAILED, RunState.PLANNING),
    (RunState.FAILED, RunState.EXECUTING),
    (RunState.CANCELLED, RunState.PLANNING),
    (RunState.CREATED, RunState.EXECUTING),
    (RunState.CREATED, RunState.WAITING_APPROVAL),
    (RunState.PLANNING, RunState.OUTCOME_UNKNOWN),
    (RunState.WAITING_APPROVAL, RunState.PLANNING),
    (RunState.WAITING_APPROVAL, RunState.VERIFYING),
    (RunState.EXECUTING, RunState.VERIFYING),
    (RunState.EXECUTING, RunState.COMPLETED),
    (RunState.OUTCOME_UNKNOWN, RunState.VERIFYING),
    (RunState.VERIFYING, RunState.PLANNING),
]


@pytest.mark.parametrize(("current", "target"), ALLOWED)
def test_allowed_transitions(current: RunState, target: RunState) -> None:
    assert target in ALLOWED_TRANSITIONS[current]
    assert_transition(current, target)


@pytest.mark.parametrize(("current", "target"), FORBIDDEN)
def test_forbidden_transitions_raise(current: RunState, target: RunState) -> None:
    assert target not in ALLOWED_TRANSITIONS[current]
    with pytest.raises(InvalidTransition):
        assert_transition(current.value, target.value)


def test_terminal_states_have_no_outgoing_transitions() -> None:
    for state in (RunState.COMPLETED, RunState.FAILED, RunState.CANCELLED):
        assert is_terminal(state)
        assert ALLOWED_TRANSITIONS[state] == frozenset()
    for state in RunState:
        if state not in {RunState.COMPLETED, RunState.FAILED, RunState.CANCELLED}:
            assert not is_terminal(state)


def test_every_run_state_is_covered_by_the_transition_table() -> None:
    assert set(ALLOWED_TRANSITIONS) == set(RunState)
    # Every non-terminal state must be able to reach a terminal state or waiting-approval.
    assert ALLOWED_TRANSITIONS[RunState.OUTCOME_UNKNOWN]
