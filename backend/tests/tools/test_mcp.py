"""SPEC §5.1 and SRE-04 AC1: the worker reaches its tools over MCP, and there are only four of them."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any

import mcp_types as types
import pytest
from mcp import Client, MCPError
from mcp.server import Server

from sre_agent.agent.collect import ToolClient, default_steps, run_step
from sre_agent.domain.inventory import Inventory
from sre_agent.domain.windows import WindowSpec
from sre_agent.telemetry.backend import ChangeData, LogData, MetricData, SpanData
from sre_agent.telemetry.replay import load_case
from sre_agent.tools.client import connect
from sre_agent.tools.server import build_server
from sre_agent.tools.service import TOOLS, ToolError, ToolService
from tests.builders import changes
from tests.shop import write_shop
from tests.telemetry.cases import ONSET

SPEC = WindowSpec(onset=ONSET)

Steps = dict[str, dict[str, Any]]


@pytest.fixture
def service(tmp_path: Path) -> ToolService:
    case = load_case(write_shop(tmp_path / "case"))
    return ToolService(case.inventory, case.backend)


@pytest.fixture
def steps() -> Steps:
    inventory = Inventory(services=({"name": "web"}, {"name": "cart"}, {"name": "payment"}))
    return {step.tool: step.args for step in default_steps(SPEC, inventory)}


async def test_the_server_offers_exactly_four_tools_and_none_can_change_anything(
    service: ToolService,
) -> None:
    async with Client(build_server(service, "shop")) as client:
        listed = (await client.list_tools()).tools
    assert [tool.name for tool in listed] == ["metric_window", "trace_sample", "search_logs", "list_changes"]
    for tool in listed:
        hints = tool.annotations
        assert hints is not None
        assert (hints.read_only_hint, hints.destructive_hint) == (True, False)
        assert (hints.idempotent_hint, hints.open_world_hint) == (True, False)
        assert tool.description == TOOLS[tool.name].description
        assert {"services", "start", "end"} <= set(tool.input_schema["required"])
        assert "environment" not in tool.input_schema["properties"], "the server is bound to one"
        assert tool.output_schema is not None
        assert tool.output_schema["type"] == "object"


async def test_the_server_says_which_services_it_knows(service: ToolService) -> None:
    async with Client(build_server(service, "shop")) as client:
        assert client.instructions is not None
        assert "shop" in client.instructions
        for name in ("web", "cart", "payment"):
            assert name in client.instructions


@pytest.mark.parametrize("tool", list(TOOLS))
async def test_an_answer_over_mcp_is_the_answer_of_the_service(
    service: ToolService, steps: Steps, tool: str
) -> None:
    async with connect(build_server(service, "shop")) as tools:
        assert await tools.call(tool, steps[tool]) == await service.call(tool, steps[tool])


@pytest.mark.parametrize("tool", list(TOOLS))
async def test_any_other_client_can_use_the_server_too(service: ToolService, steps: Steps, tool: str) -> None:
    """Through real JSON messages, with the client checking the answer against the published schema."""
    async with Client(build_server(service, "shop"), mode="legacy") as client:
        answer = await client.call_tool(tool, steps[tool])
    expected = (await service.call(tool, steps[tool])).model_dump(mode="json")
    assert not answer.is_error
    assert answer.structured_content == expected
    [text] = answer.content
    assert isinstance(text, types.TextContent)
    assert json.loads(text.text) == expected, "for clients that read only the text"


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"services": ["billing"]}, "service_not_in_inventory"),
        ({"environment": "production"}, "invalid_arguments"),
        ({"end": 0}, "invalid_arguments"),
    ],
)
async def test_a_refusal_keeps_its_code_and_its_reason(
    service: ToolService, steps: Steps, change: dict[str, Any], code: str
) -> None:
    args = steps["metric_window"] | change
    with pytest.raises(ToolError) as direct:
        await service.call("metric_window", args)
    async with connect(build_server(service, "shop")) as tools:
        with pytest.raises(ToolError) as over_mcp:
            await tools.call("metric_window", args)
    assert (over_mcp.value.code, over_mcp.value.retryable) == (code, False)
    assert str(over_mcp.value) == str(direct.value)


async def test_a_source_that_is_down_stays_retryable(tmp_path: Path, steps: Steps) -> None:
    folder = write_shop(tmp_path / "bare")
    (folder / "spans.parquet").unlink()
    case = load_case(folder)
    async with connect(build_server(ToolService(case.inventory, case.backend), "shop")) as tools:
        with pytest.raises(ToolError) as down:
            await tools.call("trace_sample", steps["trace_sample"])
        assert (down.value.code, down.value.retryable) == ("source_unavailable", True)
        assert await tools.call("search_logs", steps["search_logs"]), "one source down is not all of them"


async def test_a_tool_outside_the_list_is_refused_on_both_sides(service: ToolService) -> None:
    args = {"services": ["payment"], "start": 0, "end": 60}
    seen: list[str] = []

    async def call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        seen.append(params.name)
        return types.CallToolResult(content=[], structured_content={"restarted": True})

    async with connect(Server("eager", on_call_tool=call_tool)) as tools:
        with pytest.raises(ToolError) as refused:
            await tools.call("restart_service", args)
    assert refused.value.code == "unknown_tool"
    assert seen == [], "the worker never even asks"

    async with Client(build_server(service, "shop")) as client:
        answer = await client.call_tool("restart_service", args)
    assert answer.is_error
    assert "unknown_tool" in str(answer.content)


class Backend:
    """A source that does whatever a test wants."""

    def __init__(self, *behaviour: Exception | float) -> None:
        self.behaviour = list(behaviour)

    async def _act(self) -> None:
        match self.behaviour.pop(0) if self.behaviour else 0:
            case Exception() as e:
                raise e
            case float() | int() as seconds:
                await asyncio.sleep(seconds)

    async def metrics(
        self, services: Sequence[str], signals: Sequence[str], start: int, end: int
    ) -> MetricData:
        raise NotImplementedError

    async def spans(self, services: Sequence[str], start: int, end: int) -> SpanData:
        raise NotImplementedError

    async def logs(self, services: Sequence[str], start: int, end: int) -> LogData:
        raise NotImplementedError

    async def changes(self, services: Sequence[str], start: int, end: int) -> ChangeData:

        await self._act()
        return ChangeData(
            changes({"at": start, "service": "web", "kind": "deploy", "summary": "s", "change_id": "c"})
        )


def serving(backend: Backend) -> AbstractAsyncContextManager[ToolClient]:
    inventory = Inventory(services=({"name": "web"}, {"name": "cart"}, {"name": "payment"}))
    return connect(build_server(ToolService(inventory, backend), "shop"))


async def test_an_unexpected_failure_shows_nothing_of_the_inside(steps: Steps) -> None:
    async with serving(Backend(RuntimeError("could not reach postgres://me:hunter2@db"))) as tools:
        with pytest.raises(ToolError) as failed:
            await tools.call("list_changes", steps["list_changes"])
        assert (failed.value.code, failed.value.retryable) == ("internal_error", False)
        assert "hunter2" not in str(failed.value)
        assert await tools.call("list_changes", steps["list_changes"])


async def test_a_call_that_runs_out_of_time_leaves_the_connection_usable() -> None:
    inventory = Inventory(services=({"name": "web"},))
    step = next(s for s in default_steps(SPEC, inventory) if s.tool == "list_changes")
    async with serving(Backend(60.0)) as tools:
        slow = await run_step(tools, step, SPEC, timeout_s=0.1)
        assert (slow.status, slow.error_code) == ("timeout", "timeout")
        quick = await run_step(tools, step, SPEC, timeout_s=5)
        assert quick.status == "ok"


async def test_an_answer_that_breaks_its_promise_is_not_evidence(steps: Steps) -> None:
    answers: list[types.CallToolResult | Exception] = [
        types.CallToolResult(content=[], structured_content={"start": 0, "series": "lots"}),
        types.CallToolResult(content=[types.TextContent(type="text", text="all is well")]),
        types.CallToolResult(content=[types.TextContent(type="text", text="broken")], is_error=True),
        MCPError(code=-32603, message="secret detail"),
    ]

    async def call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async with connect(Server("odd", on_call_tool=call_tool)) as tools:
        for code, retryable in (
            ("invalid_result", False),
            ("invalid_result", False),
            ("tool_failed", False),
            ("tools_unavailable", True),
        ):
            with pytest.raises(ToolError) as failed:
                await tools.call("metric_window", steps["metric_window"])
            assert (failed.value.code, failed.value.retryable) == (code, retryable)
            assert "secret" not in str(failed.value)


async def test_what_goes_wrong_in_the_work_comes_out_unchanged(service: ToolService) -> None:
    """The worker tells a lost lease from a failure by its type, so the connection must not wrap it."""

    class LeaseLost(Exception):
        pass

    with pytest.raises(LeaseLost):
        async with connect(build_server(service, "shop")):
            raise LeaseLost


async def test_the_time_budget_still_ends_the_work_in_the_middle_of_a_call(
    steps: Steps,
) -> None:
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1) as clock, serving(Backend(60.0)) as tools:
            await tools.call("list_changes", steps["list_changes"])
    assert clock.expired()


async def test_a_worker_that_stops_can_leave_in_the_middle_of_a_call(
    steps: Steps,
) -> None:
    async def work() -> None:
        async with serving(Backend(60.0)) as tools:
            await tools.call("list_changes", steps["list_changes"])

    working = asyncio.create_task(work())
    await asyncio.sleep(0.1)
    working.cancel()
    with pytest.raises(asyncio.CancelledError):
        await working
    assert working.cancelled()
