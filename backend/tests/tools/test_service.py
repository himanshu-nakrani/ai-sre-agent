"""SPEC §5.3 step 3 and §10: arguments are untrusted. Code decides what a tool may touch."""

from pathlib import Path

import pytest

from sre_agent.telemetry.replay import load_case
from sre_agent.tools.results import ChangeList, LogSearch, MetricWindow, TraceSample
from sre_agent.tools.service import TOOLS, ToolError, ToolService
from tests.builders import BASE, log, logs, metrics, span, spans
from tests.telemetry.cases import write_case

WINDOW = {"start": BASE, "end": BASE + 600}


@pytest.fixture
def tools(tmp_path: Path) -> ToolService:
    case = load_case(
        write_case(
            tmp_path / "case",
            metrics=metrics((0, "cart", "cpu", 1.0)),
            spans=spans(span("t", "a", "web")),
            logs=logs(log("cart", "timeout talking to redis")),
        )
    )
    return ToolService(case.inventory, case.backend)


def test_only_the_four_read_only_tools_exist() -> None:
    assert set(TOOLS) == {"metric_window", "trace_sample", "search_logs", "list_changes"}


async def test_each_tool_returns_its_own_result(tools: ToolService) -> None:
    assert isinstance(await tools.call("metric_window", {"services": ["cart"], **WINDOW}), MetricWindow)
    assert isinstance(await tools.call("trace_sample", {"services": ["web"], **WINDOW}), TraceSample)
    assert isinstance(await tools.call("search_logs", {"services": ["cart"], **WINDOW}), LogSearch)
    assert isinstance(await tools.call("list_changes", {"services": ["cart"], **WINDOW}), ChangeList)


async def test_an_alias_is_resolved_to_the_canonical_name(tools: ToolService) -> None:
    result = await tools.call("metric_window", {"services": ["Storefront", "web"], **WINDOW})
    assert {s.service for s in result.missing} == {"web"}, "one service, asked for twice"


@pytest.mark.parametrize(
    ("tool", "args", "code"),
    [
        ("restart_service", {"services": ["cart"], **WINDOW}, "unknown_tool"),
        ("metric_window", {"services": ["billing"], **WINDOW}, "service_not_in_inventory"),
        ("metric_window", {"services": ["cart; drop table"], **WINDOW}, "service_not_in_inventory"),
        ("metric_window", {"services": [], **WINDOW}, "invalid_arguments"),
        ("metric_window", {"services": ["cart"], "signals": ["secrets"], **WINDOW}, "invalid_arguments"),
        ("metric_window", {"services": ["cart"], "environment": "prod", **WINDOW}, "invalid_arguments"),
        ("metric_window", {"services": ["cart"], "start": BASE, "end": BASE}, "invalid_arguments"),
        ("metric_window", {"services": ["cart"], "start": BASE, "end": BASE + 90}, "invalid_arguments"),
        ("metric_window", {"services": ["cart"], "start": BASE, "end": BASE + 86_400}, "invalid_arguments"),
        ("search_logs", {"services": ["cart"], "query": "x" * 201, **WINDOW}, "invalid_arguments"),
        ("search_logs", {"services": ["cart"], "query": "a\x00b", **WINDOW}, "invalid_arguments"),
    ],
)
async def test_bad_arguments_are_refused_before_any_source_is_asked(
    tools: ToolService, tool: str, args: dict[str, object], code: str
) -> None:
    with pytest.raises(ToolError) as refused:
        await tools.call(tool, args)
    assert refused.value.code == code


async def test_an_unavailable_source_keeps_its_own_error_code(tmp_path: Path) -> None:
    case = load_case(write_case(tmp_path / "bare"))
    with pytest.raises(ToolError) as failed:
        await ToolService(case.inventory, case.backend).call("trace_sample", {"services": ["web"], **WINDOW})
    assert failed.value.code == "source_unavailable"
    assert failed.value.retryable
