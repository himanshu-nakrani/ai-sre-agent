"""Model plans are untrusted input until every argument is bound in code."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel

from sre_agent.agent.planning import (
    InvestigationPlan,
    PlannedCheck,
    focused_plan,
    step_from_next_check,
    validate_plan,
)
from sre_agent.domain.alert import Alert
from sre_agent.domain.inventory import Inventory, Service
from sre_agent.domain.model_call import ModelCallRecord
from sre_agent.domain.report import NextCheck
from sre_agent.model.types import ModelRequest, ModelResult

ALERT = Alert(fingerprint="checkout-errors", service="checkout", onset=1_800_000, severity="high")
SPEC = ALERT.window
INVENTORY = Inventory(
    services=(Service(name="checkout"), Service(name="payment", aliases=("pay",)))
)


def check(**changes: Any) -> PlannedCheck:
    args: dict[str, Any] = {
        "tool": "search_logs",
        "services": ("pay",),
        "start": SPEC.start,
        "end": SPEC.end,
        "step_seconds": SPEC.step,
        "query": "error",
        "reason": "Find the payment error",
    }
    return PlannedCheck(**(args | changes))


def test_plan_binds_aliases_and_tool_arguments() -> None:
    [step] = validate_plan(InvestigationPlan(checks=(check(),)), SPEC, INVENTORY)
    assert step.tool == "search_logs"
    assert step.args["services"] == ["payment"]
    assert step.args["query"] == "error"
    assert step.reason == "Find the payment error"


@pytest.mark.parametrize(
    "changes",
    [
        {"services": ("unknown",)},
        {"end": SPEC.end + SPEC.step},
        {"step_seconds": SPEC.step + 10},
        {"tool": "trace_sample", "query": "error"},
        {"tool": "metric_window", "query": "error"},
    ],
)
def test_plan_rejects_unapproved_or_unobservable_calls(changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        validate_plan(InvestigationPlan(checks=(check(**changes),)), SPEC, INVENTORY)


def test_next_check_must_stay_on_the_observation_grid() -> None:
    args = {
        "services": ["payment"],
        "start": SPEC.start,
        "end": SPEC.end + SPEC.step,
        "step_seconds": SPEC.step,
    }
    check_out = NextCheck(tool="metric_window", service="payment", query="Did it recover?", args=args)
    assert step_from_next_check(check_out, SPEC, INVENTORY) is None


def test_next_check_can_run_a_named_log_query_on_the_grid() -> None:
    args = {
        "services": ["pay"],
        "start": SPEC.start,
        "end": SPEC.end,
        "step_seconds": SPEC.step,
        "query": "error",
    }
    check_out = NextCheck(tool="search_logs", service="payment", query="What failed?", args=args)
    step = step_from_next_check(check_out, SPEC, INVENTORY)
    assert step is not None
    assert step.args["services"] == ["payment"]
    assert step.args["query"] == "error"


class FakeModel:
    model_id = "fake"
    model_revision = "fake-v1"

    def __init__(self, value: BaseModel | None) -> None:
        self.value = value
        self.requests: list[ModelRequest[Any]] = []

    async def complete[ModelT: BaseModel](self, request: ModelRequest[ModelT]) -> ModelResult[ModelT]:
        self.requests.append(request)
        value = self.value
        assert value is None or isinstance(value, request.response_format)
        return ModelResult(
            value=value,  # type: ignore[arg-type]
            record=ModelCallRecord(
                operation=request.operation,
                model_id=self.model_id,
                model_revision=self.model_revision,
                prompt_revision=request.prompt_revision,
                status="ok" if value is not None else "error",
                input_tokens=3,
                output_tokens=5,
                error_code=None if value is not None else "model_unavailable",
            ),
        )


async def test_semantically_invalid_plan_is_recorded_and_ignored() -> None:
    records: list[ModelCallRecord] = []

    async def record(entry: ModelCallRecord) -> None:
        records.append(entry)

    plan = InvestigationPlan(checks=(check(services=("unknown",)),))
    steps = await focused_plan(FakeModel(plan), ALERT, INVENTORY, record)
    assert steps == []
    assert len(records) == 1
    assert records[0].status == "invalid"
    assert records[0].error_code == "invalid_plan"
    assert (records[0].input_tokens, records[0].output_tokens) == (3, 5)


async def test_planner_prompt_redacts_alert_controlled_secrets() -> None:
    records: list[ModelCallRecord] = []

    async def record(entry: ModelCallRecord) -> None:
        records.append(entry)

    alert = ALERT.model_copy(
        update={
            "fingerprint": "password=fake-alert-secret",
            "affected_route": "POST /checkout?token=fake-route-secret",
        }
    )
    model = FakeModel(InvestigationPlan(checks=()))
    await focused_plan(model, alert, INVENTORY, record)

    prompt = model.requests[0].prompt
    assert "fake-alert-secret" not in prompt
    assert "fake-route-secret" not in prompt
    assert "[redacted:token]" in prompt


async def test_planner_prompt_preserves_an_absent_route() -> None:
    records: list[ModelCallRecord] = []

    async def record(entry: ModelCallRecord) -> None:
        records.append(entry)

    model = FakeModel(InvestigationPlan(checks=()))
    await focused_plan(model, ALERT, INVENTORY, record)
    assert ALERT.affected_route is None
    assert '"affected_route":null' in model.requests[0].prompt


async def test_planner_resume_does_not_call_the_provider_twice() -> None:
    records: list[ModelCallRecord] = []

    async def record(entry: ModelCallRecord) -> None:
        records.append(entry)

    model = FakeModel(InvestigationPlan(checks=()))
    await focused_plan(model, ALERT, INVENTORY, record)
    await focused_plan(model, ALERT, INVENTORY, record, history=records)

    assert len(model.requests) == 1
    assert len(records) == 1
    assert records[0].call_key
