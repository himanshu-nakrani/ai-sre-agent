"""The four live sources as one environment, read through the tools like any other."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

import pytest

from sre_agent.telemetry.adapters import check_settings, open_backend
from sre_agent.telemetry.live import OtelDemoSettings, open_otel_demo
from sre_agent.telemetry.live.names import MENTIONS_SWITCH
from sre_agent.tools.results import ToolResult
from sre_agent.tools.service import TOOLS, ToolError, ToolService
from tests.telemetry.live.demo import ALERT, BROKE_AT, DEPLOY, INVENTORY, Demo, Fault
from tests.telemetry.live.sources import START, at

EVERYTHING: Mapping[str, Any] = {
    "services": list(INVENTORY.names),
    "start": ALERT.window.start,
    "end": ALERT.window.end,
    "step_seconds": 60,
}


@asynccontextmanager
async def tools_of(demo: Demo, *, now: int = START + 3600) -> AsyncIterator[ToolService]:
    settings = check_settings("otel_demo", demo.config)
    assert isinstance(settings, OtelDemoSettings)
    async with open_otel_demo(settings, INVENTORY, transport=demo.transport, clock=at(now)) as backend:
        yield ToolService(INVENTORY, backend)


async def results(demo: Demo) -> dict[str, ToolResult]:
    async with tools_of(demo) as tools:
        return {tool: await tools.call(tool, EVERYTHING) for tool in TOOLS}


@pytest.mark.parametrize("cluster", [False, True])
@pytest.mark.parametrize("fault", ["paymentFailure", "paymentUnreachable"])
async def test_what_turned_the_fault_on_never_leaves_the_tools(fault: Fault, cluster: bool) -> None:
    demo = Demo(fault, cluster=cluster)
    told = {tool: result.model_dump_json() for tool, result in (await results(demo)).items()}

    switches = re.compile(rf"{MENTIONS_SWITCH}|payment(Failure|Unreachable)|emitRawPii")
    assert all(switches.search(said) for said in demo.said.values()), "there is something to hide"
    assert set(demo.said) == {"prometheus", "jaeger", "opensearch", *(["kubernetes"] if cluster else [])}
    assert {tool: switches.findall(text) for tool, text in told.items()} == {tool: [] for tool in TOOLS}
    assert not any("configmap" in path for path in demo.paths)


@pytest.mark.parametrize("cluster", [False, True])
async def test_every_tool_has_something_to_tell(cluster: bool) -> None:
    said = await results(Demo("paymentFailure", cluster=cluster))

    metrics = said["metric_window"].model_dump()
    signals = {(s["service"], s["signal"]) for s in metrics["series"]}
    expected = {"error_rate", "latency", "request_rate", "cpu", "memory", "disk_io"}
    assert {signal for service, signal in signals if service == "payment"} == (
        expected | {"sockets"} if cluster else expected
    )
    traces = said["trace_sample"].model_dump()
    edges = {(p["caller"], p["callee"]) for p in traces["paths"]}
    assert edges == {
        ("frontend-proxy", "frontend"),
        ("frontend", "cart"),
        ("frontend", "checkout"),
        ("checkout", "cart"),
        ("checkout", "payment"),
    }
    assert not traces["sampled"]
    logs = said["search_logs"].model_dump()
    assert {s["service"] for s in logs["services"] if any(s["lines"])} == {
        "frontend-proxy",
        "checkout",
        "payment",
    }
    changes = said["list_changes"].model_dump()
    if cluster:
        assert [(c["service"], c["kind"], c["at"] - START) for c in changes["changes"]] == [
            ("ad", "scale", 900),
            ("cart", "deploy", 8 * 60),
        ]
    else:
        assert (changes["coverage"], changes["changes"]) == ("not_recorded", [])


@pytest.mark.parametrize(
    ("down", "tool"),
    [
        ("prometheus", "metric_window"),
        ("jaeger", "trace_sample"),
        ("opensearch", "search_logs"),
        ("kubernetes", "list_changes"),
    ],
)
async def test_a_source_that_is_down_leaves_the_others(down: str, tool: str) -> None:
    demo = Demo("paymentFailure", cluster=True)
    demo.down = {down}
    async with tools_of(demo) as tools:
        with pytest.raises(ToolError) as refused:
            await tools.call(tool, EVERYTHING)
        assert (refused.value.code, refused.value.retryable) == ("source_unavailable", True)
        for other in TOOLS.keys() - {tool}:
            await tools.call(other, EVERYTHING)


async def test_the_shipped_settings_work_where_the_credentials_of_a_pod_are_missing() -> None:
    config = json.loads((DEPLOY / "kubernetes.json").read_text())
    settings = check_settings("otel_demo", config)
    assert check_settings("otel_demo", settings.model_dump(mode="json")) == settings, "it can be stored"
    assert isinstance(settings, OtelDemoSettings)

    demo = Demo(None, cluster=True)
    async with open_otel_demo(settings, INVENTORY, transport=demo.transport, clock=at(START + 3600)) as shop:
        tools = ToolService(INVENTORY, shop)
        with pytest.raises(ToolError, match="Kubernetes needs a certificate authority"):
            await tools.call("list_changes", EVERYTHING)
        await tools.call("trace_sample", EVERYTHING)


async def test_the_adapter_needs_no_connection_to_open() -> None:
    config = Demo(None, cluster=False).config
    async with open_backend("otel_demo", config, INVENTORY) as backend:
        nothing = await backend.changes(INVENTORY.names, START, START + BROKE_AT)
    assert (nothing.frame.height, nothing.coverage) == (0, "not_recorded")
