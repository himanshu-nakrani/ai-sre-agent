"""SPEC §5.3 step 3: collection is deterministic, bounded, and honest about what it could not get."""

import asyncio
from collections.abc import Mapping
from typing import Any

from sre_agent.agent.collect import Step, default_steps, run_step
from sre_agent.domain.inventory import Inventory, Service
from sre_agent.domain.windows import WindowSpec
from sre_agent.tools.results import Change, ChangeList, ToolResult
from sre_agent.tools.service import TOOLS, ToolError

SPEC = WindowSpec(onset=1_700_000_040)
INVENTORY = Inventory(services=(Service(name="web"), Service(name="cart")))


def test_the_default_plan_asks_every_source_about_every_service_once() -> None:
    steps = default_steps(SPEC, INVENTORY)
    assert [s.tool for s in steps] == ["metric_window", "trace_sample", "search_logs", "list_changes"]
    for step in steps:
        parsed = TOOLS[step.tool].arguments.model_validate(step.args)
        assert parsed.services == ("web", "cart")
        assert (parsed.start, parsed.end) == (SPEC.start, SPEC.end)


class Client:
    def __init__(self, answer: ToolResult | Exception | None = None) -> None:
        self.answer = answer

    async def call(self, tool: str, args: Mapping[str, Any]) -> ToolResult:
        if self.answer is None:
            await asyncio.sleep(30)
        if isinstance(self.answer, Exception):
            raise self.answer
        assert self.answer is not None
        return self.answer


STEP = Step(tool="list_changes", args={"services": ["web"], "start": SPEC.start, "end": SPEC.end})


async def test_a_good_answer_becomes_observations() -> None:
    result = ChangeList(
        start=SPEC.start, end=SPEC.end, step=60, data_until=None, coverage="not_recorded", changes=[]
    )
    outcome = await run_step(Client(result), STEP, SPEC, timeout_s=1)
    assert (outcome.status, outcome.source, outcome.error_code) == ("ok", "change", None)
    assert [o.signal for o in outcome.observations] == ["changes"]


async def test_an_observation_says_when_something_was_taken_out_of_it() -> None:
    def change(summary: str) -> Change:
        return Change(
            change_id=summary, at=SPEC.start, service="web", kind="deploy", summary=summary, version=None
        )

    result = ChangeList(
        start=SPEC.start,
        end=SPEC.end,
        step=60,
        data_until=None,
        coverage="recorded",
        changes=[change("deployed by [redacted:email]"), change("deployed by a robot")],
    )
    outcome = await run_step(Client(result), STEP, SPEC, timeout_s=1)
    assert {o.redacted: "[redacted:email]" in o.summary for o in outcome.observations} == {
        True: True,
        False: False,
    }


async def test_a_source_that_hangs_is_cut_off_and_reported() -> None:
    outcome = await run_step(Client(), STEP, SPEC, timeout_s=0.05)
    assert (outcome.status, outcome.error_code) == ("timeout", "timeout")
    assert outcome.observations == []
    assert outcome.latency_ms >= 50


async def test_refusals_and_outages_are_told_apart() -> None:
    down = await run_step(
        Client(ToolError("source_unavailable", "down", retryable=True)), STEP, SPEC, timeout_s=1
    )
    assert (down.status, down.error_code, down.retryable) == ("error", "source_unavailable", True)
    refused = await run_step(Client(ToolError("invalid_arguments", "end: bad")), STEP, SPEC, timeout_s=1)
    assert (refused.status, refused.error_code, refused.retryable) == ("rejected", "invalid_arguments", False)


async def test_an_unexpected_crash_in_a_source_does_not_end_the_investigation() -> None:
    outcome = await run_step(Client(RuntimeError("secret connection string")), STEP, SPEC, timeout_s=1)
    assert (outcome.status, outcome.error_code) == ("error", "internal_error")
    assert "secret" not in (outcome.message or "")


async def test_the_investigation_can_run_out_of_time_before_the_tool_does() -> None:
    during = await run_step(Client(), STEP, SPEC, timeout_s=10, time_left_s=0.05)
    assert (during.status, during.error_code, during.retryable) == ("timeout", "time_budget", False)
    never_started = await run_step(Client(RuntimeError("called")), STEP, SPEC, timeout_s=10, time_left_s=0)
    assert (never_started.status, never_started.error_code) == ("timeout", "time_budget")
