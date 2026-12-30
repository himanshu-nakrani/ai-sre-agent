"""Log lines as the collector of the demo shop stores them."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from sre_agent.telemetry.backend import LogData, SourceUnavailable
from sre_agent.telemetry.live import opensearch as module
from sre_agent.telemetry.live.names import Names
from sre_agent.telemetry.live.opensearch import OpenSearch, OpenSearchSettings
from sre_agent.telemetry.live.source import SETTLE_S
from tests.telemetry.live.sources import SHOP, START, Fake, always, at


def stamp(seconds: float, digits: int = 9) -> str:
    """Go and Java write nanoseconds, others fewer digits or none."""
    when = datetime.fromtimestamp(START + seconds, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")
    whole, fraction = when.split(".")
    fraction = (fraction + "123")[:digits]
    return f"{whole}.{fraction}Z" if fraction else f"{whole}Z"


def line(
    service: str,
    body: str,
    *,
    at: float = 0,
    written: str | None = None,
    number: int | None = None,
    text: str | None = None,
    has: dict[str, Any] | None = None,
) -> dict[str, Any]:
    severity = {"number": number, "text": text}
    return {
        "@timestamp": written or stamp(at),
        "observedTimestamp": stamp(at + 0.2),
        "body": body,
        "severity": {k: v for k, v in severity.items() if v},
        "resource": {"service.name": service, "service.namespace": "opentelemetry-demo"},
        "attributes": {**(has or {}), "data_stream": {"type": "record"}},
    }


def found(*lines: dict[str, Any], total: int | None = None, **more: Any) -> dict[str, Any]:
    return {
        "took": 7,
        "timed_out": False,
        "_shards": {"total": 1, "successful": 1, "skipped": 0, "failed": 0},
        "hits": {
            "total": {"value": len(lines) if total is None else total, "relation": "eq"},
            "hits": [{"_index": "otel-logs-2023-11-14", "_id": "x", "_source": one} for one in lines],
        },
        **more,
    }


def moment(text: str) -> datetime:
    return datetime.fromisoformat(text)


class Logs(Fake):
    """Answers as OpenSearch would: lines that arrived in the range, or the newest one."""

    def __init__(self, *lines: dict[str, Any]) -> None:
        super().__init__(self._search)
        self.lines = lines

    def _search(self, _: dict[str, str]) -> Any:
        asked = self.queries[-1]
        limits = asked["query"]["bool"]["filter"][0]["range"]["observedTimestamp"]
        after, before = moment(limits.get("gte", "1970-01-01T00:00:00Z")), moment(limits["lt"])
        hits = [one for one in self.lines if after <= moment(one["observedTimestamp"]) < before]
        hits.sort(key=lambda one: moment(one["observedTimestamp"]), reverse=True)
        return found(*hits[: asked["size"]], total=len(hits))

    @property
    def queries(self) -> list[dict[str, Any]]:
        return [json.loads(request.content) for request in self.requests]


async def read(
    fake: Fake, *services: str, now: float = START + 3600, minutes: int = 2, **more: Any
) -> LogData:
    adapter = OpenSearch(fake.source, Names(SHOP), at(now), **more)
    return await adapter.logs(services or SHOP.names, START, START + 60 * minutes)


async def rows(fake: Fake, *services: str) -> list[dict[str, Any]]:
    return (await read(fake, *services)).frame.sort("ts_us").to_dicts()


async def test_a_line_has_one_shape_with_recorded_telemetry() -> None:
    entry = {**line("checkout", "placing order\n", at=12.611482, number=9, text="INFO"), "traceId": "4bf9"}
    assert await rows(Logs(entry)) == [
        {
            "ts_us": START * 1_000_000 + 12_611_482,
            "service": "checkout",
            "level": "info",
            "message": "placing order",
            "trace_id": "4bf9",
        }
    ]


async def test_a_line_that_does_not_say_when_it_was_written_counts_from_when_it_arrived() -> None:
    entry = line("checkout", "Requesting quote", at=30, written="1970-01-01T00:00:00Z")
    [row] = await rows(Logs(entry))
    assert row["ts_us"] == START * 1_000_000 + 30_200_000


@pytest.mark.parametrize("digits", [0, 1, 3, 6, 9])
async def test_times_come_with_any_number_of_digits(digits: int) -> None:
    entry = line("checkout", "x", at=12, written=stamp(12.5, digits))
    [row] = await rows(Logs(entry))
    assert row["ts_us"] // 1_000_000 == START + 12


@pytest.mark.parametrize(
    ("severity", "level"),
    [
        ({"number": 17, "text": "ERROR"}, "error"),
        ({"number": 13, "text": "warn"}, "warn"),
        ({"number": 9, "text": "Information"}, "info"),
        ({"number": 21}, "fatal"),
        ({"number": 24}, "fatal"),
        ({"text": "Warning"}, "Warning"),  # the summary knows every spelling
        ({}, None),  # the proxy says nothing, which is not the same as "info"
    ],
)
async def test_the_level_comes_from_the_number_first(severity: dict[str, Any], level: str | None) -> None:
    [row] = await rows(Logs(line("frontend", "x", **severity)))
    assert row["level"] == level


@pytest.mark.parametrize(
    ("has", "message"),
    [
        ({"error": "rpc error: code = Unavailable"}, "failed to charge card: rpc error: code = Unavailable"),
        ({"exception.message": "Invalid token."}, "failed to charge card: Invalid token."),
        ({"err": {"type": "Error", "message": "Invalid token."}}, "failed to charge card: Invalid token."),
        ({"error": "card"}, "failed to charge card"),  # the text says it already
        ({"error": True}, "failed to charge card"),
        ({"err": {"code": 13}}, "failed to charge card"),
        ({"user_id": "u1"}, "failed to charge card"),
    ],
)
async def test_the_error_behind_a_line_is_part_of_it(has: dict[str, Any], message: str) -> None:
    [row] = await rows(Logs(line("checkout", "failed to charge card", number=17, has=has)))
    assert row["message"] == message


async def test_lines_are_asked_for_by_arrival_and_kept_by_when_they_were_written() -> None:
    fake = Logs(
        line("checkout", "before", at=-0.1),
        line("checkout", "in the last second", at=119.95),  # arrives after the window
        line("checkout", "after", at=120.0),
    )
    kept = [row["message"] for row in await rows(fake)]
    assert kept == ["before", "in the last second"]  # the summary cuts the start, as it does for recordings

    ranges = [q["query"]["bool"]["filter"][0]["range"]["observedTimestamp"] for q in fake.queries[1:]]
    assert [(r["gte"][11:19], r["lt"][11:19]) for r in ranges] == [
        ("22:14:00", "22:15:00"),
        ("22:15:00", "22:16:00"),
        ("22:16:00", "22:16:30"),
    ]


async def test_lines_that_are_still_on_their_way_are_not_judged() -> None:
    fake = Logs(line("checkout", "old", at=10), line("checkout", "fresh", at=70))
    data = await read(fake, minutes=10, now=START + 60 + SETTLE_S)
    assert data.frame["message"].to_list() == ["old"]

    fake = Logs(line("checkout", "fresh", at=1))
    data = await read(fake, now=START + SETTLE_S)
    assert (data.frame.height, data.data_until, fake.requests) == (0, None, [])


async def test_a_quiet_service_does_not_make_the_source_look_stale() -> None:
    fake = Logs(line("frontend", "still here", at=117))
    data = await read(fake, "payment")
    assert (data.frame.height, data.data_until) == (0, START + 117)


async def test_the_names_a_service_goes_by_are_all_asked_for() -> None:
    fake = Logs(line("checkoutservice", "x"), line("kafka", "y"), line("frontend", "z"))
    assert [row["service"] for row in await rows(fake, "checkout")] == ["checkout"]
    asked = fake.queries[-1]["query"]["bool"]["filter"][1]["terms"]["resource.service.name.keyword"]
    assert asked == ["checkout", "checkoutservice", "oteldemo.CheckoutService"]


async def test_the_fault_switches_leave_no_trace() -> None:
    fake = Logs(
        line("payment", "Payment request failed. Invalid token.", number=13),
        line("payment", "flagd resolver: connected", number=9),
        line("payment", "charge failed", number=17, has={"error": "Payment Fail Feature Flag Enabled"}),
        line("flagd", "variant on for paymentFailure"),
    )
    assert [row["message"] for row in await rows(fake)] == ["Payment request failed. Invalid token."]


async def test_a_minute_with_too_many_lines_keeps_the_errors_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "MAX_LINES", 2)
    few, many = ([line("checkout", f"line {i}", at=i) for i in range(n)] for n in (2, 3))
    assert not (await read(Logs(*few))).truncated
    fake = Logs(*many)
    assert (await read(fake)).truncated
    [severest] = fake.queries[1]["sort"]
    assert severest["severity.number"] == {"order": "desc", "missing": "_last", "unmapped_type": "long"}


@pytest.mark.parametrize(
    ("more", "says"),
    [
        ({"timed_out": True}, "could not search everything"),
        ({"_shards": {"total": 3, "successful": 2, "failed": 1}}, "could not search everything"),
        ({"_shards": {"total": 3, "successful": 2, "failed": 0}}, "could not search everything"),
        ({"_shards": {"total": 0, "successful": 0, "failed": 0}}, "has no index of that name"),
    ],
)
async def test_half_an_answer_with_status_200_is_a_failure(more: dict[str, Any], says: str) -> None:
    with pytest.raises(SourceUnavailable, match=says):
        await read(Fake(always(found(line("checkout", "x"), **more))))


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(401),
        httpx.Response(503, json={"error": {"type": "search_phase_execution_exception"}, "status": 503}),
        {"error": {"type": "index_not_found_exception"}},
    ],
)
async def test_an_error_is_never_a_quiet_minute(answer: Any) -> None:
    with pytest.raises(SourceUnavailable):
        await read(Fake(always(answer)))


async def test_the_index_is_a_name_and_never_a_path() -> None:
    settings = OpenSearchSettings.model_validate({"url": "http://source.test"})
    assert settings.index == "otel-logs-*"
    for index in ("logs/_doc", "a,b", "*", "../_all", "_all", "logs-*?x=1", "Logs"):
        with pytest.raises(ValidationError):
            OpenSearchSettings.model_validate({"url": "http://source.test", "index": index})

    fake = Fake(always(found()))
    await read(fake, index="my-logs-*")
    asked = {(request.method, request.url.path) for request in fake.requests}
    assert asked == {("POST", "/base/my-logs-*/_search")}  # nothing but searches
