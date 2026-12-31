"""Deterministic checks on the collector trajectory recorded for an evaluation case."""

from __future__ import annotations

from sre_agent.domain.steps import MAX_CALLS, MAX_ROUNDS, SOURCE_OF
from sre_agent.evals.predictions import Prediction, TrajectoryCall

DEFAULT_COLLECTORS = ("metric_window", "trace_sample", "search_logs", "list_changes")
_ALLOWED = frozenset(SOURCE_OF)


def trajectory_errors(prediction: Prediction) -> list[str]:
    """Return every structural trajectory violation in a stable order.

    The production graph remains the authority for focused-check arguments. This check covers the durable
    tool/round shape: the four default collectors first, bounded calls and rounds, and at most one later
    check.
    """
    calls = prediction.trajectory
    errors: list[str] = list(prediction.policy_errors)
    if prediction.tool_calls != len(calls):
        errors.append(f"tool_calls {prediction.tool_calls} does not match trajectory length {len(calls)}")
    if max(prediction.tool_calls, len(calls)) > MAX_CALLS:
        count = max(prediction.tool_calls, len(calls))
        errors.append(f"trajectory has {count} calls; maximum is {MAX_CALLS}")

    for index, call in enumerate(calls):
        if call.tool not in _ALLOWED:
            errors.append(f"call at index {index} uses unknown or mutating tool {call.tool!r}")
        if not 1 <= call.round <= MAX_ROUNDS:
            errors.append(f"call at index {index} has round {call.round}; expected 1..{MAX_ROUNDS}")
    if not 1 <= prediction.rounds <= MAX_ROUNDS:
        errors.append(f"prediction rounds {prediction.rounds}; expected 1..{MAX_ROUNDS}")

    expected_rounds = max((call.round for call in calls), default=1)
    if prediction.rounds != expected_rounds:
        errors.append(f"prediction rounds {prediction.rounds} do not match call rounds {expected_rounds}")

    for index, expected in enumerate(DEFAULT_COLLECTORS):
        actual = calls[index] if index < len(calls) else None
        if actual is not None and actual.tool == expected and actual.round == 1:
            continue
        shown = "<missing>" if actual is None else _call(actual)
        errors.append(
            f"initial collector mismatch at index {index}: expected {expected} round 1, actual {shown}"
        )
        break

    later = [index for index, call in enumerate(calls) if call.round == 2]
    if len(later) > 1:
        errors.append(f"round 2 has {len(later)} calls; expected at most one named check")
    if later and any(call.round == 1 for call in calls[later[0] + 1 :]):
        errors.append("round 1 call appears after round 2; collectors must retain graph order")
    return errors


def _call(call: TrajectoryCall) -> str:
    return f"{call.tool} round {call.round}"
