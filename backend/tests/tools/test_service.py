"""SPEC §5.3 step 3 and §10: arguments are untrusted. Code decides what a tool may touch."""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from sre_agent.telemetry.backend import TelemetryBackend
from sre_agent.telemetry.replay import load_case
from sre_agent.tools.results import ChangeList, LogSearch, MetricWindow, TraceSample
from sre_agent.tools.service import TOOLS, ToolError, ToolService
from tests.builders import BASE, changes, log, logs, metrics, span, spans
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


async def test_a_trace_sample_is_about_the_services_that_were_asked_for(tmp_path: Path) -> None:
    rows = spans(
        span("t", "a", "web"),
        span("t", "b", "web", parent="a", kind="client", peer="cart"),
        span("t", "c", "cart", parent="b"),
        span("t", "d", "web", parent="a", kind="client", peer="payment"),
    )
    case = load_case(write_case(tmp_path / "case", spans=rows))
    asked = {"services": ["cart", "payment"], **WINDOW}
    found = await ToolService(case.inventory, case.backend).call("trace_sample", asked)
    assert isinstance(found, TraceSample)
    assert [(p.caller, p.callee) for p in found.paths] == [("web", "cart"), ("web", "payment")]
    assert [s.service for s in found.services] == ["cart"]
    assert [(u.service, u.calls) for u in found.untraced] == [("payment", 1)]


async def test_only_services_of_the_inventory_are_named_in_a_trace(tmp_path: Path) -> None:
    """Spans of anybody else are left out. A call to them went to an address, and not to a service."""
    rows = spans(
        span("t", "a", "web"),
        span("t", "b", "web", parent="a", kind="client", peer="cards.example.com"),
        span("t", "c", "web", parent="a", kind="client", peer="shadow", address="10.0.0.9:80"),
        span("t", "d", "shadow", parent="c"),
        span("t", "e", "shadow", parent="d", kind="client", peer="cart"),
        span("t", "f", "cart", parent="e"),
        span("t", "g", "web", parent="a", kind="client", peer="payment"),
        span("t", "h", "web", parent="a", kind="internal", operation="render"),
    )
    case = load_case(write_case(tmp_path / "case", spans=rows))
    asked = {"services": ["web", "cart", "payment"], **WINDOW}
    found = await ToolService(case.inventory, case.backend).call("trace_sample", asked)
    assert isinstance(found, TraceSample)
    [path] = found.paths
    assert (path.caller, path.callee) == ("web", "payment")
    assert path.unknown_addresses == [], "no address was recorded, which is not the same as a wrong one"
    assert [(o.service, o.address) for o in found.outside] == [
        ("web", "10.0.0.9:80"),
        ("web", "cards.example.com"),
    ]
    [trace] = found.exemplars
    assert {s.service for s in trace.spans} == {"web", "cart"}
    assert [s.peer for s in trace.spans if s.kind == "client"] == [
        "cards.example.com",
        "10.0.0.9:80",
        "payment",
    ]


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
    tmp_path: Path, tool: str, args: dict[str, object], code: str
) -> None:
    source = AsyncMock(spec=TelemetryBackend)
    with pytest.raises(ToolError) as refused:
        await ToolService(load_case(write_case(tmp_path / "case")).inventory, source).call(tool, args)
    assert refused.value.code == code
    assert not source.mock_calls


async def test_an_unavailable_source_keeps_its_own_error_code(tmp_path: Path) -> None:
    case = load_case(write_case(tmp_path / "bare"))
    with pytest.raises(ToolError) as failed:
        await ToolService(case.inventory, case.backend).call("trace_sample", {"services": ["web"], **WINDOW})
    assert failed.value.code == "source_unavailable"
    assert failed.value.retryable


SECRETS = ("ann@example.com", "4432-8015-6152-0454", "hunter2")
LEAKY = "ann@example.com paid with 4432-8015-6152-0454, password=hunter2, and it failed"


async def test_nothing_leaves_a_tool_unredacted(tmp_path: Path) -> None:
    """Every text a source controls, in every tool that shows one."""
    failing = {"error": True, "code": "Internal", "message": LEAKY}
    case = load_case(
        write_case(
            tmp_path / "case",
            spans=spans(
                span("t", "a", "web", route=f"/pay/{LEAKY}", operation=LEAKY, **failing),
                span(
                    "t",
                    "b",
                    "web",
                    parent="a",
                    kind="client",
                    peer="cart",
                    operation=LEAKY,
                    address=LEAKY,
                    **failing,
                ),
                span("t", "c", "web", parent="a", kind="client", peer=LEAKY),
                span("t", "d", "web", parent="a", kind="client", operation=LEAKY),
            ),
            logs=logs(log("cart", LEAKY, level="error")),
            changes=changes(
                {"at": BASE, "service": "cart", "kind": "config", "summary": LEAKY, "change_id": "c1"}
            ),
            coverage="recorded",
        )
    )
    tools = ToolService(case.inventory, case.backend)
    for tool in ("trace_sample", "search_logs", "list_changes"):
        shown = (await tools.call(tool, {"services": ["cart", "web"], **WINDOW})).model_dump_json()
        assert "[redacted:email]" in shown
        assert "[redacted:card]" in shown
        for secret in SECRETS:
            assert secret not in shown, f"{tool} shows {secret}"


async def test_a_secret_at_the_length_limit_is_not_left_half_visible(tmp_path: Path) -> None:
    for padding in range(270, 330):
        line = "x" * padding + " error: card 4432-8015-6152-0454 declined"
        case = load_case(write_case(tmp_path / str(padding), logs=logs(log("cart", line, level="error"))))
        found = await ToolService(case.inventory, case.backend).call(
            "search_logs", {"services": ["cart"], **WINDOW}
        )
        assert "4432" not in found.model_dump_json()


async def test_searching_for_a_secret_does_not_confirm_it(tmp_path: Path) -> None:
    case = load_case(write_case(tmp_path / "case", logs=logs(log("cart", LEAKY, level="error"))))
    tools = ToolService(case.inventory, case.backend)
    for guess, matches in (("hunter2", 0), ("paid", 1)):
        found = await tools.call("search_logs", {"services": ["cart"], "query": guess, **WINDOW})
        assert isinstance(found, LogSearch)
        assert sum(found.services[0].matches or []) == matches
