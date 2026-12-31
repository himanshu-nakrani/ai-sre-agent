"""Structural trajectory checks use only synthetic predictions."""

from __future__ import annotations

import pytest

from sre_agent.domain.steps import MAX_CALLS
from sre_agent.evals.predictions import Prediction, TrajectoryCall
from sre_agent.evals.trajectory import DEFAULT_COLLECTORS, trajectory_errors


def prediction(
    calls: list[TrajectoryCall], *, tool_calls: int | None = None, rounds: int | None = None
) -> Prediction:
    return Prediction(
        case_id="case",
        arm="synthetic",
        run_id="run",
        state="insufficient_evidence",
        suspected_service=None,
        tool_calls=len(calls) if tool_calls is None else tool_calls,
        trajectory=calls,
        rounds=max((call.round for call in calls), default=1) if rounds is None else rounds,
        wall_ms=1,
    )


def defaults() -> list[TrajectoryCall]:
    return [TrajectoryCall(tool=tool, round=1) for tool in DEFAULT_COLLECTORS]


def test_default_and_bounded_focused_checks_are_valid() -> None:
    calls = [
        *defaults(),
        TrajectoryCall(tool="metric_window", round=1),
        TrajectoryCall(tool="search_logs", round=2),
    ]
    assert trajectory_errors(prediction(calls)) == []


def test_separate_policy_errors_are_included_without_becoming_fabrication() -> None:
    answer = prediction(defaults()).model_copy(update={"policy_errors": ["citation policy"]})
    assert trajectory_errors(answer)[0] == "citation policy"
    assert answer.invalid_citations == 0


def test_the_first_initial_collector_mismatch_names_index_expected_and_actual() -> None:
    calls = defaults()
    calls[1] = TrajectoryCall(tool="search_logs", round=1)
    expected = (
        "initial collector mismatch at index 1: expected trace_sample round 1, "
        "actual search_logs round 1"
    )
    assert expected in trajectory_errors(prediction(calls))


def test_a_missing_initial_collector_is_a_mismatch_at_its_index() -> None:
    errors = trajectory_errors(prediction(defaults()[:2]))
    assert "initial collector mismatch at index 2: expected search_logs round 1, actual <missing>" in errors


@pytest.mark.parametrize("tool", ["delete_service", "shell", "unknown"])
def test_unknown_and_mutating_tools_are_rejected(tool: str) -> None:
    calls = [*defaults(), TrajectoryCall(tool=tool, round=1)]
    assert f"call at index 4 uses unknown or mutating tool {tool!r}" in trajectory_errors(prediction(calls))


def test_call_count_and_prediction_round_must_match_the_trajectory() -> None:
    assert "tool_calls 5 does not match trajectory length 4" in trajectory_errors(
        prediction(defaults(), tool_calls=5)
    )
    assert "prediction rounds 2 do not match call rounds 1" in trajectory_errors(
        prediction(defaults(), rounds=2)
    )


def test_call_and_prediction_rounds_stay_within_the_graph_budget() -> None:
    calls = [*defaults(), TrajectoryCall(tool="search_logs", round=3)]
    errors = trajectory_errors(prediction(calls, rounds=3))
    assert "call at index 4 has round 3; expected 1..2" in errors
    assert "prediction rounds 3; expected 1..2" in errors


def test_over_budget_calls_are_rejected() -> None:
    calls = [
        *defaults(),
        *(TrajectoryCall(tool="metric_window", round=1) for _ in range(MAX_CALLS - 3)),
    ]
    assert len(calls) == MAX_CALLS + 1
    assert f"trajectory has {MAX_CALLS + 1} calls; maximum is {MAX_CALLS}" in trajectory_errors(
        prediction(calls)
    )


def test_round_two_can_add_only_one_later_named_check() -> None:
    calls = [
        *defaults(),
        TrajectoryCall(tool="search_logs", round=2),
        TrajectoryCall(tool="metric_window", round=2),
    ]
    assert "round 2 has 2 calls; expected at most one named check" in trajectory_errors(prediction(calls))
