"""SPEC §5.4: replay is an adapter. It answers the same questions as a live source, from files."""

from pathlib import Path

import pytest

from sre_agent.telemetry.backend import SourceUnavailable
from sre_agent.telemetry.replay import load_case
from tests.builders import BASE, changes, log, logs, metrics, span, spans
from tests.telemetry.cases import ONSET, write_case


@pytest.fixture
def case(tmp_path: Path) -> Path:
    return write_case(
        tmp_path / "case_1",
        metrics=metrics((0, "cart", "cpu", 1.0), (10, "cart", "cpu", 2.0), (10, "web", "cpu", 9.0)),
        spans=spans(
            span("t1", "a", "web", at=0),
            span("t1", "b", "web", parent="a", kind="client", peer="cart", at=0),
            span("t1", "c", "cart", parent="b", at=0),
            span("t2", "d", "web", at=5),
        ),
        logs=logs(log("cart", "one", at=0), log("web", "two", at=20)),
    )


def test_a_case_carries_its_alert_and_inventory_but_no_label(case: Path) -> None:
    loaded = load_case(case)
    assert loaded.environment == "replay-case_1"
    assert loaded.alert.onset == ONSET
    assert loaded.inventory.names == ("web", "cart", "payment")
    assert loaded.inventory.addresses["payment"] == ("payment:50051",)


async def test_metrics_are_limited_to_what_was_asked(case: Path) -> None:
    data = await load_case(case).backend.metrics(["cart"], ["cpu"], BASE, BASE + 10)
    assert data.frame["value"].to_list() == [1.0]
    assert (data.resolution_s, data.latency_stat, data.data_until) == (10, "p90", BASE)


async def test_data_until_is_about_the_source_and_not_the_query(case: Path) -> None:
    backend = load_case(case).backend
    data = await backend.metrics(["payment"], ["cpu"], BASE, BASE + 3600)
    assert data.frame.is_empty()
    assert data.data_until == BASE + 10, "the source has data; this service just has none"
    assert (await backend.logs(["cart"], BASE, BASE + 3600)).data_until == BASE + 20
    assert (await backend.spans(["cart"], BASE, BASE + 3600)).data_until == BASE + 5


async def test_asking_for_one_service_returns_whole_traces_through_it(case: Path) -> None:
    data = await load_case(case).backend.spans(["cart"], BASE, BASE + 60)
    assert set(data.frame["trace_id"]) == {"t1"}
    assert data.frame.height == 3, "its caller's spans are needed to see the call"


async def test_a_call_that_never_arrived_is_a_trace_through_the_callee_too(tmp_path: Path) -> None:
    lost = spans(
        span("t1", "a", "web", at=0),
        span("t1", "b", "web", parent="a", kind="client", peer="cart", at=0, error=True),
        span("t2", "d", "web", at=5),
    )
    data = await load_case(write_case(tmp_path / "lost", spans=lost)).backend.spans(["cart"], BASE, BASE + 60)
    assert set(data.frame["span_id"]) == {"a", "b"}, "cart wrote nothing, and that is what matters"


async def test_an_absent_source_is_unavailable_rather_than_empty(tmp_path: Path) -> None:
    backend = load_case(write_case(tmp_path / "bare", metrics=metrics((0, "cart", "cpu", 1.0)))).backend
    with pytest.raises(SourceUnavailable):
        await backend.spans(["cart"], BASE, BASE + 60)
    with pytest.raises(SourceUnavailable):
        await backend.logs(["cart"], BASE, BASE + 60)


async def test_changes_say_whether_they_are_recorded_at_all(tmp_path: Path) -> None:
    unrecorded = load_case(write_case(tmp_path / "a", metrics=metrics((0, "cart", "cpu", 1.0)))).backend
    assert (await unrecorded.changes(["cart"], BASE, BASE + 60)).coverage == "not_recorded"

    row = {"at": BASE + 5, "service": "cart", "kind": "deploy", "summary": "1.4", "change_id": "c1"}
    recorded = load_case(write_case(tmp_path / "b", changes=changes(row), coverage="recorded")).backend
    data = await recorded.changes(["cart"], BASE, BASE + 60)
    assert (data.coverage, data.frame.height) == ("recorded", 1)
