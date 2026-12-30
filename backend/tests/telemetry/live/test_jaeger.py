"""Traces as the demo shop records them: who called whom, who answered, and what went wrong."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest

from sre_agent.telemetry.backend import SourceUnavailable, SpanData
from sre_agent.telemetry.live import jaeger as module
from sre_agent.telemetry.live.jaeger import Jaeger
from sre_agent.telemetry.live.names import Names
from sre_agent.telemetry.live.source import SETTLE_S
from tests.telemetry.live.otlp import CLIENT, CONSUMER, ERROR, INTERNAL, OK, PRODUCER, SERVER, answer, span
from tests.telemetry.live.sources import SHOP, START, Fake, always, at

NOTHING = httpx.Response(404, text="rpc error: No traces found\n", headers={"content-type": "text/plain"})
CHARGE = {"rpc.system": "grpc", "rpc.service": "oteldemo.PaymentService", "rpc.method": "Charge"}


async def read(fake: Fake, *services: str, now: float = START + 3600, minutes: int = 1) -> SpanData:
    adapter = Jaeger(fake.source, Names(SHOP), at(now))
    return await adapter.spans(services or SHOP.names, START, START + 60 * minutes)


async def rows(fake: Fake, *services: str, minutes: int = 1) -> dict[str, dict[str, Any]]:
    data = await read(fake, *services, minutes=minutes)
    return {row["span_id"]: row for row in data.frame.iter_rows(named=True)}


def charge(trace: str, **more: Any) -> dict[str, Any]:
    """Checkout's call to payment, as its Go client records it."""
    has = {**CHARGE, **more.pop("has", {})}
    return span(trace, "call", CLIENT, name="oteldemo.PaymentService/Charge", has=has, **more)


async def test_a_call_and_its_answer_have_one_shape_with_recorded_telemetry() -> None:
    fake = Fake(
        always(
            answer(
                ("checkout", [charge("t1", at=1.5, ms=12.5, has={"rpc.grpc.status_code": 0})]),
                (
                    "payment",
                    [
                        span(
                            "t1",
                            "served",
                            SERVER,
                            parent="call",
                            name="oteldemo.PaymentService/Charge",
                            at=1.502,
                            ms=8,
                            has={"rpc.grpc.status_code": 0},
                        )
                    ],
                ),
                version="3.2.0",
            )
        )
    )
    found = await rows(fake)

    assert found["call"] == {
        "trace_id": "t1",
        "span_id": "call",
        "parent_id": None,
        "service": "checkout",
        "kind": "client",
        "operation": "oteldemo.PaymentService/Charge",
        "peer_service": "payment",
        "peer_address": None,
        "start_us": START * 1_000_000 + 1_500_000,
        "duration_us": 12_500,
        "error": False,  # a finished span without an error status is a success, not an unknown
        "status_code": "0",
        "status_message": None,
        "route": None,
        "version": "3.2.0",
    }
    assert (found["served"]["kind"], found["served"]["parent_id"]) == ("server", "call")


async def test_each_minute_is_asked_for_whole_traces() -> None:
    fake = Fake(always(NOTHING))
    data = await read(fake, minutes=3)

    assert [one["query.startTimeMin"][11:19] for one in fake.asked] == ["22:14:00", "22:15:00", "22:16:00"]
    assert {one["query.startTimeMax"][11:19] for one in fake.asked} == {"22:15:00", "22:16:00", "22:17:00"}
    assert {one["query.searchDepth"] for one in fake.asked} == {str(module.MAX_TRACES)}
    # Asking for one service's traces would leave out the calls that never reached it.
    assert not any("query.serviceName" in one for one in fake.asked)
    assert (data.frame.height, data.data_until, data.sampled) == (0, None, False)


async def test_a_trace_that_is_still_being_written_is_not_read() -> None:
    fake = Fake(always(NOTHING))
    await read(fake, minutes=10, now=START + 90 + SETTLE_S)
    assert [one["query.startTimeMax"][11:19] for one in fake.asked] == ["22:15:00", "22:15:30"]


async def test_a_trace_that_two_minutes_return_counts_once() -> None:
    fake = Fake(always(answer(("checkout", [charge("t1", at=59.9)]))))
    data = await read(fake, minutes=3)
    assert data.frame.height == 1


async def test_a_call_that_nobody_answered_is_part_of_the_callees_traces() -> None:
    """This is all there is to see of a service that cannot be reached."""
    fake = Fake(
        always(
            answer(
                (
                    "checkout",
                    [
                        charge(
                            "t1",
                            status=ERROR,
                            message="name resolver error: produced zero addresses",
                            has={"rpc.grpc.status_code": 14},
                        ),
                        span("t1", "place", SERVER, name="PlaceOrder", status=ERROR),
                        span("t2", "other", SERVER, name="PlaceOrder"),
                    ],
                )
            )
        )
    )
    found = await rows(fake, "payment")

    assert set(found) == {"call", "place"}  # the whole trace, and not the one that never went to payment
    call = found["call"]
    assert (call["peer_service"], call["error"], call["status_code"]) == ("payment", True, "14")
    assert call["status_message"] == "name resolver error: produced zero addresses"


@pytest.mark.parametrize(
    ("has", "peer"),
    [
        ({"rpc.service": "oteldemo.PaymentService"}, "payment"),
        ({"rpc.method": "oteldemo.PaymentService/Charge"}, "payment"),  # the newer convention
        ({"peer.service": "payment"}, "payment"),
        ({"upstream_cluster": "frontend", "upstream_cluster.name": "frontend"}, "frontend"),
        ({"server.address": "cart", "server.port": 7070}, "cart"),
        ({"net.peer.name": "checkout", "net.peer.port": 5050}, "checkout"),
        ({"server.address": "somewhere-else", "server.port": 443}, None),
        ({}, None),
    ],
)
async def test_an_unanswered_call_is_named_by_what_the_caller_says(
    has: dict[str, Any], peer: str | None
) -> None:
    fake = Fake(always(answer(("frontend", [span("t1", "call", CLIENT, has=has)]))))
    assert (await rows(fake))["call"]["peer_service"] == peer


async def test_a_target_without_a_known_name_is_named_by_who_answers_it_at_other_times() -> None:
    to = {"rpc.service": "shop.v2.Payments"}
    fake = Fake(
        always(
            answer(
                (
                    "checkout",
                    [
                        span("t1", "answered", CLIENT, has=to),
                        span("t2", "lost", CLIENT, has=to, status=ERROR),
                        span("t3", "elsewhere", CLIENT, has={"rpc.service": "shop.v2.Gifts"}, status=ERROR),
                    ],
                ),
                ("payment", [span("t1", "served", SERVER, parent="answered")]),
            )
        )
    )
    found = await rows(fake)
    assert found["lost"]["peer_service"] == "payment"
    assert found["elsewhere"]["peer_service"] is None  # nothing says who that is, so nobody is blamed


async def test_who_answered_counts_more_than_what_the_caller_says() -> None:
    fake = Fake(
        always(
            answer(
                ("frontend", [span("t1", "call", CLIENT, has={"peer.service": "cart"})]),
                ("checkout", [span("t1", "served", SERVER, parent="call")]),
            )
        )
    )
    assert (await rows(fake))["call"]["peer_service"] == "checkout"


@pytest.mark.parametrize(
    ("has", "address"),
    [
        ({"server.address": "badAddress", "server.port": 50051}, "badAddress:50051"),
        ({"net.peer.name": "payment", "net.peer.port": "50051"}, "payment:50051"),
        # Every new container has a new IP address, so one that nobody registered says nothing.
        ({"server.address": "10.244.1.17", "server.port": 50051}, None),
        ({"server.address": "[fd00::17]", "server.port": 50051}, None),
        ({"server.address": "payment"}, None),
    ],
)
async def test_the_address_is_kept_when_it_is_a_name_and_a_port(
    has: dict[str, Any], address: str | None
) -> None:
    fake = Fake(always(answer(("checkout", [charge("t1", has=has)]))))
    assert (await rows(fake))["call"]["peer_address"] == address


async def test_errors_are_told_by_the_status_or_by_envoys_tag() -> None:
    spans = [
        span("t1", "unset", SERVER),
        span("t2", "ok", SERVER, status=OK),
        span("t3", "error", SERVER, status=ERROR),
        span("t4", "envoy", SERVER, has={"error": "true", "http.status_code": "503"}),
        span("t5", "message", SERVER, message="only said, not failed"),
    ]
    found = await rows(Fake(always(answer(("frontend", spans)))))

    assert {key: row["error"] for key, row in found.items()} == {
        "unset": False,
        "ok": False,
        "error": True,
        "envoy": True,
        "message": False,
    }
    assert found["envoy"]["status_code"] == "503"
    assert found["message"]["status_message"] is None


async def test_an_error_without_a_message_is_explained_by_its_exception() -> None:
    failed = span(
        "t1",
        "charge",
        SERVER,
        status=ERROR,
        events=[{"note": "received"}, {"exception.type": "Error", "exception.message": "Invalid token."}],
    )
    found = await rows(Fake(always(answer(("payment", [failed])))))
    assert found["charge"]["status_message"] == "Invalid token."


async def test_kinds_say_who_served_and_who_called() -> None:
    kinds = {"i": INTERNAL, "s": SERVER, "c": CLIENT, "p": PRODUCER, "r": CONSUMER}
    spans = [span(f"t{key}", key, kind) for key, kind in kinds.items()] + [span("t0", "none", 0)]
    found = await rows(Fake(always(answer(("checkout", spans)))))
    assert {key: row["kind"] for key, row in found.items()} == {
        "i": "internal",
        "s": "server",
        "c": "client",
        "p": "internal",  # the message goes to a queue, and nobody is waited for
        "r": "server",  # a message that is worked on is a request of its own
        "none": "internal",
    }


async def test_a_route_reads_like_the_one_in_an_alert() -> None:
    has = {"http.request.method": "POST", "http.route": "/api/checkout"}
    spans = [span("t1", "served", SERVER, has=has), span("t2", "call", CLIENT, has=has)]
    found = await rows(Fake(always(answer(("frontend", spans)))))
    assert found["served"]["route"] == "POST /api/checkout"
    assert found["call"]["route"] is None


async def test_services_outside_the_inventory_are_not_shown() -> None:
    fake = Fake(
        always(
            answer(
                ("kafka-secrets", [span("t1", "hidden", SERVER, name="hidden")]),
                ("frontend", [span("t1", "seen", SERVER)]),
            )
        )
    )
    assert set(await rows(fake)) == {"seen"}


async def test_what_operators_do_is_not_a_request_of_the_shop() -> None:
    """The proxy also serves Jaeger, so reading traces makes traces."""
    fake = Fake(
        always(
            answer(
                (
                    "frontend",
                    [
                        span(
                            "t1", "ours", SERVER, has={"http.url": "http://shop/jaeger/ui/api/v3/traces?a=1"}
                        ),
                        span("t1", "next", CLIENT),
                        span("t2", "shop", SERVER, has={"http.url": "http://shop/api/jaegermeister"}),
                    ],
                )
            )
        )
    )
    assert set(await rows(fake)) == {"shop"}


async def test_the_fault_switches_leave_no_trace() -> None:
    flag = {"feature_flag.key": "paymentFailure", "feature_flag.result.variant": "on"}
    fake = Fake(
        always(
            answer(
                (
                    "payment",
                    [
                        span(
                            "t1",
                            "charge",
                            SERVER,
                            name="Charge",
                            status=ERROR,
                            message="Payment Fail Feature Flag Enabled",
                            events=[flag],
                            has={"app.featureflag": True},
                        ),
                        span("t1", "a", CLIENT, name="flagd.evaluation.v1.Service/ResolveBoolean"),
                        span("t1", "b", CLIENT, name="resolve", has=flag),
                        span(
                            "t1",
                            "c",
                            CLIENT,
                            name="POST",
                            has={"url.full": "http://x:8016/ofrep/v1/evaluate"},
                        ),
                        span(
                            "t1",
                            "d",
                            CLIENT,
                            name="call",
                            has={"server.address": "flagd", "server.port": 8013},
                        ),
                        span("t1", "e", CLIENT, name="call", has={"upstream_cluster": "flagservice"}),
                    ],
                ),
                ("flagd", [span("t1", "f", SERVER, parent="a", name="ResolveBoolean")]),
            )
        )
    )
    data = await read(fake)

    [charge] = data.frame.iter_rows(named=True)
    assert (charge["span_id"], charge["error"], charge["status_message"]) == ("charge", True, None)
    assert "flag" not in str(data.frame.to_dicts()).lower()


async def test_a_full_minute_is_reported_as_a_sample(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "MAX_TRACES", 3)

    def minute(n: int) -> Callable[[dict[str, str]], Any]:
        return always(answer(("frontend", [span(f"t{i}", f"s{i}", SERVER) for i in range(n)])))

    assert not (await read(Fake(minute(2)))).sampled
    assert (await read(Fake(minute(3)))).sampled


async def test_the_newest_span_tells_how_far_the_source_got() -> None:
    fake = Fake(
        always(answer(("frontend", [span("t1", "a", SERVER, at=5), span("t2", "b", SERVER, at=41.7)])))
    )
    # Asking about a quiet service does not make the source look stale.
    assert (await read(fake, "payment")).data_until == START + 41


@pytest.mark.parametrize(
    "refused",
    [
        httpx.Response(404, text="404 page not found"),  # no such route: another version, or a wrong URL
        httpx.Response(401),
        httpx.Response(500, text="No traces found"),
        httpx.Response(200, json={"error": {"httpCode": 500, "message": "storage failed"}}),
        httpx.Response(
            200, json={"result": {"resourceSpans": [{"scopeSpans": [{"spans": [{"name": "x"}]}]}]}}
        ),
    ],
)
async def test_only_an_empty_search_is_empty(refused: httpx.Response) -> None:
    with pytest.raises(SourceUnavailable):
        await read(Fake(always(refused)))


async def test_one_minute_that_fails_fails_the_window() -> None:
    def answers(asked: dict[str, str]) -> Any:
        return httpx.Response(503) if "22:15:00" in asked["query.startTimeMin"] else NOTHING

    with pytest.raises(SourceUnavailable):
        await read(Fake(answers), minutes=3)
