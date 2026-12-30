"""The summaries every adapter shares. Each test is one rule about reading telemetry honestly."""

import math

import pytest

from sre_agent.telemetry.backend import LogData, MetricData, SpanData
from sre_agent.tools.summarise import summarise_logs, summarise_metrics, summarise_spans
from tests.builders import BASE, log, logs, metrics, span, spans

GRID = {"start": BASE, "end": BASE + 180, "step": 60}


def trace_sample(*rows: dict, known: dict[str, tuple[str, ...]] | None = None):  # type: ignore[no-untyped-def,type-arg]
    named = {r["service"] for r in rows} | {r["peer_service"] for r in rows if r["peer_service"]}
    data = SpanData(spans(*rows), data_until=BASE + 180)
    return summarise_spans(data, services=sorted(named), known_addresses=known or {}, **GRID)


def path(result, caller: str, callee: str):  # type: ignore[no-untyped-def]
    return next(p for p in result.paths if (p.caller, p.callee) == (caller, callee))


def service(result, name: str):  # type: ignore[no-untyped-def]
    return next(s for s in result.services if s.service == name)


# --- metrics -----------------------------------------------------------------


def test_metric_buckets_hold_the_median_and_their_sample_count() -> None:
    frame = metrics(
        (0, "cart", "cpu", 1.0), (1, "cart", "cpu", 3.0), (2, "cart", "cpu", 90.0), (60, "cart", "cpu", 5.0)
    )
    result = summarise_metrics(
        MetricData(frame, resolution_s=1, latency_stat="p90", data_until=BASE + 60),
        services=["cart"],
        signals=["cpu"],
        **GRID,
    )
    series = result.series[0]
    assert series.values == [3.0, 5.0, None]
    assert series.samples == [3, 1, 0]
    assert series.unit == "% of one core"
    assert result.data_until == BASE + 60


def test_a_series_nobody_recorded_is_missing_and_not_zero() -> None:
    frame = metrics((0, "cart", "cpu", 1.0), (0, "ad", "error_rate", None))
    result = summarise_metrics(
        MetricData(frame, resolution_s=1, latency_stat="p90", data_until=BASE + 60),
        services=["cart", "ad"],
        signals=["cpu", "error_rate"],
        **GRID,
    )
    assert {(s.service, s.signal) for s in result.series} == {("cart", "cpu")}
    assert {(m.service, m.signal) for m in result.missing} == {
        ("ad", "cpu"),
        ("ad", "error_rate"),
        ("cart", "error_rate"),
    }


def test_the_latency_statistic_is_named_for_what_the_source_exports() -> None:
    frame = metrics((0, "cart", "latency", 12.0))
    result = summarise_metrics(
        MetricData(frame, resolution_s=1, latency_stat="p90", data_until=None),
        services=["cart"],
        signals=["latency"],
        **GRID,
    )
    assert result.series[0].stat == "p90"


# --- traces ------------------------------------------------------------------


def test_the_gap_is_the_client_time_the_server_did_not_spend() -> None:
    result = trace_sample(
        span("t", "a", "web", ms=100),
        span("t", "b", "web", parent="a", kind="client", peer="cart", ms=80),
        span("t", "c", "cart", parent="b", ms=30),
    )
    edge = path(result, "web", "cart")
    assert edge.calls == [1, 0, 0]
    assert edge.latency_p95_ms[0] == pytest.approx(80)
    assert edge.gap_p95_ms[0] == pytest.approx(50)
    assert edge.unmatched == [0, 0, 0]
    assert edge.callee_traced


def test_a_p95_is_the_time_that_one_in_twenty_exceeds() -> None:
    rows = []
    for n in range(1, 21):
        rows += [
            span(f"t{n}", "a", "web", ms=200 + n),
            span(f"t{n}", "b", "web", parent="a", kind="client", peer="cart", ms=100 + 3 * n),
            span(f"t{n}", "c", "cart", parent="b", ms=100 + n),
        ]
    result = trace_sample(*rows)
    edge = path(result, "web", "cart")
    assert edge.latency_p95_ms[0] == 157, "the 19th of 20 calls, in order of time"
    assert edge.gap_p95_ms[0] == 38, "of the differences, not the difference of two p95"
    assert service(result, "cart").own_p95_ms[0] == 119
    assert service(result, "web").own_p95_ms[0] == 96
    assert result.routes[0].latency_p95_ms[0] == 219


def test_own_time_excludes_overlapping_downstream_calls_once() -> None:
    result = trace_sample(
        span("t", "a", "web", ms=100, at=0),
        span("t", "b", "web", parent="a", kind="client", peer="x", ms=60, at=0.010),
        span("t", "c", "web", parent="a", kind="client", peer="y", ms=60, at=0.030),
    )
    assert service(result, "web").own_p95_ms[0] == pytest.approx(20), "the calls cover 10-90 ms together"


def test_own_time_looks_through_internal_spans() -> None:
    result = trace_sample(
        span("t", "a", "web", ms=100),
        span("t", "i", "web", parent="a", kind="internal", ms=90),
        span("t", "b", "web", parent="i", kind="client", peer="cart", ms=70),
    )
    assert service(result, "web").own_p95_ms[0] == pytest.approx(30)


def test_own_time_is_withheld_when_some_calls_lost_their_parent() -> None:
    result = trace_sample(
        span("t", "a", "checkout", ms=300),
        span("u", "z", "checkout", kind="client", peer="currency", ms=200),
    )
    checkout = service(result, "checkout")
    assert not checkout.own_time_known
    assert checkout.own_p95_ms == [None, None, None]
    assert path(result, "checkout", "currency").calls[0] == 1, "the call itself still counts"


def test_an_error_is_counted_where_it_started() -> None:
    result = trace_sample(
        span("t", "a", "web", error=True, code="500"),
        span("t", "b", "web", parent="a", kind="client", peer="checkout", error=True, code="13"),
        span("t", "c", "checkout", parent="b", error=True, code="13"),
        span("t", "d", "checkout", parent="c", kind="client", peer="payment", error=True, code="2"),
        span("t", "e", "payment", parent="d", error=True, code="2", message="Invalid token"),
    )
    assert service(result, "payment").own_errors == [1, 0, 0]
    assert service(result, "checkout").own_errors == [0, 0, 0]
    assert service(result, "web").own_errors == [0, 0, 0]
    assert path(result, "checkout", "payment").errors == [0, 0, 0], "the edge only passed it on"
    assert path(result, "checkout", "payment").passed_up == [1, 0, 0]
    assert service(result, "payment").failures[0].message == "Invalid token"


def test_a_client_error_the_server_never_saw_started_on_the_edge() -> None:
    result = trace_sample(
        span("t", "c", "checkout", error=True),
        span(
            "t",
            "d",
            "checkout",
            parent="c",
            kind="client",
            peer="payment",
            error=True,
            code="14",
            message="connection refused",
            address="nowhere:50051",
        ),
        known={"payment": ("payment:50051",)},
    )
    edge = path(result, "checkout", "payment")
    assert edge.errors == [1, 0, 0]
    assert edge.unmatched == [1, 0, 0]
    assert edge.failures[0].code == "14"
    assert edge.failures[0].kind == "connection"
    assert [a.address for a in edge.unknown_addresses] == ["nowhere:50051"]
    assert service(result, "checkout").own_errors == [0, 0, 0]


@pytest.mark.parametrize(
    ("message", "kind"),
    [
        ("connect ETIMEDOUT 10.0.0.1:443", "connection"),
        ("Connection timed out", "connection"),
        ("ConnectTimeout: HTTPConnectionPool(host='payment', port=80)", "connection"),
        ("It was not possible to connect to the redis server(s)", "connection"),
        ("Unable to connect to the remote server", "connection"),
        ("couldn't connect to server", "connection"),
        ("read ECONNRESET", "connection"),
        ("socket hang up", "connection"),
        ("getaddrinfo EAI_AGAIN payment", "connection"),
        ("connect EHOSTUNREACH 10.0.0.1:443", "connection"),
        ("dial tcp 10.0.0.1:443: i/o timeout", "connection"),
        ("java.net.UnknownHostException: payment", "connection"),
        ("cURL error 6: Could not resolve host: payment", "connection"),
        ("DNS resolution failed for payment:50051", "connection"),
        ("('Connection aborted.', RemoteDisconnected('Remote end closed connection'))", "connection"),
        ("ConnectionRefusedError", "connection"),
        ("Lost connection to MySQL server during query", "connection"),
        ("Connection terminated unexpectedly", "connection"),
        ("Connection to node -1 (kafka/10.0.0.1:9092) could not be established", "connection"),
        ("Read timed out. (read timeout=5)", "timeout"),
        ("context deadline exceeded", "timeout"),
        ("the operation was aborted due to timeout", "timeout"),
        ("Timeout while waiting for the reply", "timeout"),
        ("internal error: entered unreachable code", "application"),
        ("card declined", "application"),
        ("the connection string is invalid", "application"),
        ("host is not allowed to order", "application"),
        (None, "application"),
    ],
)
def test_a_failed_call_without_a_code_is_told_apart_by_its_words(message: str | None, kind: str) -> None:
    call = {"kind": "client", "peer": "payment", "error": True, "message": message}
    edge = path(
        trace_sample(span("t", "a", "web"), span("t", "b", "web", parent="a", **call)), "web", "payment"
    )
    assert [f.kind for f in edge.failures] == [kind]


def test_failures_that_read_the_same_are_kept_apart_by_their_reason() -> None:
    failed = {"error": True, "code": "13"}
    result = trace_sample(
        span("t1", "a", "checkout", **failed),
        span("t1", "b", "checkout", parent="a", kind="client", error=True, code="14"),
        span("t2", "a", "checkout", **failed),
    )
    failures = service(result, "checkout").failures
    assert sorted((f.kind, f.code) for f in failures) == [("application", "13"), ("connection", "13")]


def test_an_untraced_callee_is_marked_so_missing_spans_mean_nothing() -> None:
    result = trace_sample(
        span("t", "a", "web"),
        span("t", "b", "web", parent="a", kind="client", peer="redis", ms=5),
    )
    edge = path(result, "web", "redis")
    assert not edge.callee_traced
    assert edge.gap_p95_ms == [None, None, None]
    assert edge.latency_p95_ms[0] == pytest.approx(5)


def test_health_checks_and_telemetry_exports_are_not_traffic() -> None:
    result = trace_sample(
        span("t", "a", "cart", operation="grpc.health.v1.Health/Check"),
        span("u", "b", "cart", operation="opentelemetry.proto.collector.trace.v1.TraceService/Export"),
        span("v", "c", "cart", operation="GetCart"),
    )
    assert service(result, "cart").requests == [1, 0, 0]


def test_entry_routes_show_user_visible_impact() -> None:
    result = trace_sample(
        span("t", "a", "web", route="POST /checkout", error=True, ms=40),
        span("u", "b", "web", route="POST /checkout", ms=20),
        span("u", "c", "cart", parent="b", route="GetCart"),
    )
    assert [(r.service, r.route) for r in result.routes] == [("web", "POST /checkout")]
    assert result.routes[0].requests == [2, 0, 0]
    assert result.routes[0].errors == [1, 0, 0]


def test_versions_are_counted_with_their_errors() -> None:
    result = trace_sample(
        span("t", "a", "cart", version="1.0"),
        span("u", "b", "cart", version="1.1", error=True, at=60),
    )
    seen = {v.version: (v.requests, v.errors) for v in service(result, "cart").versions}
    assert seen == {"1.0": (1, 0), "1.1": (1, 1)}


def test_outside_addresses_are_told_apart_and_only_those_that_matter_are_kept() -> None:
    """Twenty hosts for each of two services. One of web's rarest fails, another one takes the most time."""
    rows = [span("t", "a", "web"), span("t", "b", "cart")]
    for n in range(20):
        for i in range(3 if n < 18 else 1):
            call = {"kind": "client", "address": f"host{n:02}:443", "operation": f"GET /{i}"}
            ms, failed = 900 if n == 18 else 5, n == 19
            rows.append(span("t", f"a{n}-{i}", "web", parent="a", ms=ms, error=failed, **call))
            rows.append(span("t", f"b{n}-{i}", "cart", parent="b", ms=n + 1, **call))
    outside = trace_sample(*rows).outside
    kept = {o.address: o for o in outside if o.service == "web"}
    assert set(kept) == {f"host{n:02}:443" for n in (0, 1, 2, 3, 18, 19)}
    assert sum(kept["host00:443"].requests) == 3, "one address, whatever was asked there"
    assert sum(kept["host19:443"].errors) == 1
    assert max(v for v in kept["host18:443"].latency_p95_ms if v) == 900
    assert len([o for o in outside if o.service == "cart"]) == 5, "a quiet service has a list of its own"


def test_exemplars_prefer_traces_that_failed() -> None:
    result = trace_sample(
        *[span(f"ok{i}", f"s{i}", "web", ms=5) for i in range(20)],
        span("bad", "x", "web", ms=1, error=True, code="500"),
    )
    assert result.exemplars[0].trace_id == "bad"
    assert result.traces == 21


# --- logs --------------------------------------------------------------------


def log_search(*rows: dict, query: str | None = None):  # type: ignore[no-untyped-def,type-arg]
    return summarise_logs(
        LogData(logs(*rows), data_until=BASE + 180),
        services=["checkout", "payment", "email"],
        query=query,
        **GRID,
    )


def log_service(result, name: str):  # type: ignore[no-untyped-def]
    return next(s for s in result.services if s.service == name)


def test_a_failed_rpc_is_blamed_on_a_dependency_not_on_the_writer() -> None:
    result = log_search(
        log("checkout", "failed to charge card: rpc error: code = Unavailable desc = down", level="warning"),
        log("payment", "TypeError: token is undefined", level="error"),
    )
    assert log_service(result, "checkout").dependency_failures == [1, 0, 0]
    assert log_service(result, "checkout").own_failures == [0, 0, 0]
    assert log_service(result, "payment").own_failures == [1, 0, 0]


def test_a_missing_level_falls_back_to_the_message() -> None:
    result = log_search(
        log("payment", "Unhandled exception in handler", level=None),
        log("payment", "0 errors found, all good", level="info"),
    )
    assert log_service(result, "payment").own_failures == [1, 0, 0]
    assert log_service(result, "payment").lines == [2, 0, 0]


@pytest.mark.parametrize(
    "message", ["Unable to open the ledger", "can't read the price list", "Couldn't parse the order"]
)
def test_a_warning_counts_as_a_failure_when_it_says_so(message: str) -> None:
    assert log_service(log_search(log("payment", message, level="warn")), "payment").own_failures == [1, 0, 0]


@pytest.mark.parametrize(
    "message",
    [
        "worker exited with code = 139 (segmentation fault)",
        "process failed, exit code = 1",
        "returning grpc.StatusCode.INTERNAL: assertion failed in ChargeCard",
        "failed to parse upstream_id field: invalid literal",
        "internal error: entered unreachable code",
    ],
)
def test_a_failure_that_only_sounds_like_a_failed_call_is_the_writers_own(message: str) -> None:
    result = log_search(log("payment", message, level="error"))
    assert log_service(result, "payment").own_failures == [1, 0, 0]
    assert log_service(result, "payment").dependency_failures == [0, 0, 0]


@pytest.mark.parametrize(
    "message",
    [
        "charge: code = Internal desc = card number is malformed",
        "code = DeadlineExceeded",
        "<_InactiveRpcError of RPC that terminated with: status = StatusCode.INTERNAL details = none>",
        "Transient error StatusCode.DEADLINE_EXCEEDED encountered while exporting traces",
        "14 UNAVAILABLE: No connection established",
        "Error: socket hang up at connResetException",
        "write tcp 10.0.0.1:8080: broken pipe",
        "read ECONNRESET",
        "getaddrinfo EAI_AGAIN payment",
        "read tcp 10.0.0.1:443: i/o timeout",
        "upstream request timeout",
        "Could not reach the payment service",
        "Wasn't able to connect to redis",
        "It was not possible to connect to the redis server(s)",
        "connect ETIMEDOUT 10.0.0.1:443",
        "Connection timed out",
        "no route to host",
    ],
)
def test_a_failed_call_is_recognised_in_the_words_of_every_runtime(message: str) -> None:
    result = log_search(log("checkout", message, level="error"))
    assert log_service(result, "checkout").dependency_failures == [1, 0, 0]
    assert log_service(result, "checkout").own_failures == [0, 0, 0]


@pytest.mark.parametrize(
    "level", ["crit", "CRITICAL", "emerg", "alert", "fail", "E", "F", "ERROR ", "Severe"]
)
def test_every_way_to_write_a_severe_level_is_understood(level: str) -> None:
    result = log_search(log("payment", "disk is full, stopping", level=level))
    assert log_service(result, "payment").own_failures == [1, 0, 0]


@pytest.mark.parametrize("level", ["I", "dbug", "trce", " info", "Verbose"])
def test_a_harmless_level_makes_a_line_harmless_whatever_it_says(level: str) -> None:
    result = log_search(log("payment", "0 failed, no error", level=level))
    assert log_service(result, "payment").own_failures == [0, 0, 0]
    assert log_service(result, "payment").lines == [1, 0, 0]


def test_no_kind_of_line_crowds_out_another() -> None:
    chatty = [
        log("payment", f"{word} accepted", at=n / 10)
        for word in ("charge", "refund", "hold", "release", "quote", "void")
        for n in range(9)
    ]
    result = log_search(
        *chatty,
        log("payment", "TypeError: token is undefined", level="error"),
        log("payment", "could not reach email: connection refused", level="error"),
        query="accepted",
    )
    kinds = [t.kind for t in log_service(result, "payment").templates]
    assert sorted(kinds) == ["dependency", "match", "match", "match", "match", "match", "own"]


def test_similar_lines_share_a_template_with_ids_masked() -> None:
    result = log_search(
        log("payment", "charge 1234 failed for order 9f8e7d6c5b4a in 12ms", level="error"),
        log("payment", "charge 77 failed for order aabbccddeeff in 9ms", level="error", at=61),
    )
    templates = log_service(result, "payment").templates
    assert len(templates) == 1
    assert templates[0].count == 2
    assert templates[0].template == "charge # failed for order # in #ms"
    assert templates[0].first == BASE
    assert templates[0].last == BASE + 61


def test_a_dependency_named_in_the_message_is_recorded() -> None:
    result = log_search(log("checkout", "could not reach email: connection refused", level="error"))
    assert log_service(result, "checkout").templates[0].mentions == ["email"]


def test_a_query_must_match_every_term_and_is_not_a_pattern() -> None:
    rows = [log("payment", "Charge request received."), log("payment", "Charge refused"), log("email", ".*")]
    assert log_service(log_search(*rows, query="charge received"), "payment").matches == [1, 0, 0]
    result = log_search(*rows, query=".*")
    assert log_service(result, "email").matches == [1, 0, 0]
    assert log_service(result, "payment").matches == [0, 0, 0]


def test_a_silent_service_is_listed_as_silent() -> None:
    result = log_search(log("payment", "ok"))
    assert log_service(result, "email").lines == [0, 0, 0]


def test_results_are_finite_json() -> None:
    result = trace_sample(span("t", "a", "web"))
    assert not any(isinstance(v, float) and not math.isfinite(v) for v in result.services[0].own_p95_ms)
    assert type(result).model_validate_json(result.model_dump_json()) == result
