"""Tool results become observations: one claim each, with numbers, sample sizes and a stable identity."""

import pytest

from sre_agent.domain.windows import WindowSpec
from sre_agent.evidence.observe import observe
from sre_agent.telemetry.backend import ChangeData, LogData, MetricData, SpanData
from sre_agent.tools.summarise import summarise_changes, summarise_logs, summarise_metrics, summarise_spans
from tests.builders import BASE, changes, log, logs, metrics, span, spans

SPEC = WindowSpec(onset=BASE + 30 * 60)
GRID = {"start": SPEC.start, "end": SPEC.end, "step": SPEC.step}


def metric_result(signal: str, before: float, after: float, *, until: int = 40 * 60, service: str = "cart"):  # type: ignore[no-untyped-def]
    rows = [(t, service, signal, before if t < 30 * 60 else after) for t in range(0, until, 10)]
    data = MetricData(metrics(*rows), resolution_s=10, latency_stat="p90", data_until=BASE + until - 10)
    return summarise_metrics(data, services=[service], signals=[signal], **GRID)


def test_a_rise_becomes_a_deviating_observation_with_its_numbers() -> None:
    [obs] = observe(metric_result("cpu", 2.0, 40.0), SPEC)
    assert (obs.source, obs.service, obs.signal, obs.verdict) == ("metric", "cart", "cpu", "deviating")
    assert obs.first == SPEC.onset
    assert obs.data["baseline"] == 2.0
    assert obs.data["incident"] == 40.0
    assert obs.sample_size == 240
    assert not obs.partial
    assert "2" in obs.summary
    assert "40" in obs.summary
    assert "10 of 10" in obs.summary


def test_a_truncated_window_is_flagged_in_the_observation_itself() -> None:
    [obs] = observe(metric_result("cpu", 2.0, 40.0, until=34 * 60), SPEC)
    assert obs.partial
    assert "incident window covers 4 of 10 buckets" in obs.data["notes"]
    assert "4 of 4 incident buckets" in obs.summary


def test_a_service_that_fell_silent_at_the_alert_is_not_healthy() -> None:
    rows = [(t, "web", "cpu", 2.0) for t in range(0, 40 * 60, 10)]
    rows += [(t, "cart", "cpu", 2.0) for t in range(0, 30 * 60, 10)]
    data = MetricData(metrics(*rows), resolution_s=10, latency_stat="p90", data_until=SPEC.end - 10)
    result = summarise_metrics(data, services=["cart", "web"], signals=["cpu"], **GRID)
    found = {o.service: o for o in observe(result, SPEC)}
    assert (found["web"].verdict, found["cart"].verdict) == ("healthy", "insufficient")
    assert "incident window covers 0 of 10 buckets" in found["cart"].summary, "it says why"


def test_a_rise_that_is_too_short_to_count_is_said_to_be_one() -> None:
    rows = [(t, "cart", "cpu", 40.0 if t >= 38 * 60 else 2.0) for t in range(0, 40 * 60, 10)]
    data = MetricData(metrics(*rows), resolution_s=10, latency_stat="p90", data_until=SPEC.end - 10)
    [obs] = observe(summarise_metrics(data, services=["cart"], signals=["cpu"], **GRID), SPEC)
    assert obs.verdict == "insufficient"
    assert "abnormal in 2 of 10 incident buckets, but not in 3 in a row" in obs.summary


def test_the_same_question_gets_the_same_identity() -> None:
    first, second = observe(metric_result("cpu", 2, 40), SPEC), observe(metric_result("cpu", 2, 40), SPEC)
    assert first[0].source_event_id == second[0].source_event_id
    other = observe(metric_result("memory", 2, 40), SPEC)
    assert other[0].source_event_id != first[0].source_event_id


def test_request_rate_is_context_and_never_a_symptom() -> None:
    [obs] = observe(metric_result("request_rate", 10.0, 0.0), SPEC)
    assert obs.verdict == "context"
    assert "10" in obs.summary


def test_traffic_leaves_out_minutes_that_were_hardly_measured() -> None:
    """Two samples are not a minute, and a minute without data is not one without traffic."""
    rows = [(t, "web", "request_rate", 80.0) for t in range(20 * 60, 33 * 60, 10)]
    rows += [(t, "web", "request_rate", 4.0) for t in (33 * 60, 33 * 60 + 10)]
    data = MetricData(metrics(*rows), resolution_s=10, latency_stat="p90", data_until=BASE + 33 * 60 + 10)
    [traffic] = observe(summarise_metrics(data, services=["web"], signals=["request_rate"], **GRID), SPEC)
    assert (traffic.data["baseline"], traffic.data["incident"]) == (80.0, 80.0)
    assert traffic.partial
    assert traffic.data["notes"] == [
        "baseline covers 10 of 30 buckets",
        "incident window covers 4 of 10 buckets",
        "1 of 10 incident buckets had too few samples",
    ]


def trace_result(rows, known=None, *, sampled=False):  # type: ignore[no-untyped-def]
    return summarise_spans(
        SpanData(spans(*rows), data_until=SPEC.end, sampled=sampled),
        services=sorted({r["service"] for r in rows}),
        known_addresses=known or {},
        **GRID,
    )


def checkout_trace(i: int, t: float, *, connect: bool):  # type: ignore[no-untyped-def]
    root = span(f"t{i}", "a", "checkout", at=t, ms=50, error=not connect, code=None if connect else "13")
    call = span(
        f"t{i}",
        "b",
        "checkout",
        parent="a",
        kind="client",
        peer="payment",
        at=t,
        ms=20,
        error=not connect,
        code=None if connect else "UNAVAILABLE",
        message=None if connect else "dial tcp: lookup nowhere: no such host",
        address="payment:50051" if connect else "nowhere:50051",
    )
    return [root, call, span(f"t{i}", "c", "payment", parent="b", at=t, ms=8)] if connect else [root, call]


def test_an_unreachable_callee_yields_positive_and_inconclusive_evidence() -> None:
    rows = [r for i in range(480) for r in checkout_trace(i, i * 5, connect=i * 5 < 30 * 60)]
    result = trace_result(rows, {"payment": ("payment:50051",)})
    found = {(o.signal, o.service, o.peer): o for o in observe(result, SPEC)}

    errors = found["call_errors", "payment", "checkout"]
    assert errors.verdict == "deviating"
    assert errors.data["failure_kind"] == "connection"
    assert "no such host" in errors.summary

    address = found["address_mismatch", "payment", "checkout"]
    assert address.verdict == "deviating"
    assert "nowhere:50051" in address.summary

    missing = found["unmatched_calls", "payment", "checkout"]
    assert missing.verdict == "context"
    assert "inconclusive" in missing.summary


def test_sums_over_a_cut_window_are_flagged_as_well() -> None:
    """SRE-03 AC3. They have no buckets of their own to be missing, so it has to be said."""
    rows = [
        r
        for i in range(12 * 14)
        for r in checkout_trace(i, 20 * 60 + i * 5, connect=20 * 60 + i * 5 < 30 * 60)
    ]
    for row in rows:
        if row["service"] == "checkout":
            row["version"] = "2.0" if row["start_us"] >= (BASE + 30 * 60) * 1_000_000 else "1.9"
    found = {o.signal: o for o in observe(trace_result(rows, {"payment": ("payment:50051",)}), SPEC)}
    for signal in ("unmatched_calls", "address_mismatch", "version"):
        assert found[signal].partial, signal
        assert found[signal].data["notes"] == [
            "baseline covers 10 of 30 buckets",
            "incident window covers 4 of 10 buckets",
        ]


def test_error_rates_need_enough_requests_to_mean_anything() -> None:
    rows = [r for i in range(80) for r in checkout_trace(i, i * 30, connect=i * 30 < 30 * 60)]
    result = trace_result(rows)
    errors = next(o for o in observe(result, SPEC) if o.signal == "call_errors")
    assert errors.verdict == "insufficient", "two calls a minute cannot support an error rate"


def test_own_failures_and_dependency_failures_are_separate_log_observations() -> None:
    rows = [log("cart", "ok", at=t) for t in range(0, 40 * 60, 10)]
    rows += [log("cart", "Unhandled exception", at=t, level="error") for t in range(30 * 60, 40 * 60, 5)]
    result = summarise_logs(LogData(logs(*rows), data_until=SPEC.end), services=["cart"], query=None, **GRID)
    found = {o.signal: o for o in observe(result, SPEC)}
    assert found["error_logs"].verdict == "deviating"
    assert "Unhandled exception" in found["error_logs"].summary
    assert found["dependency_logs"].verdict == "healthy"


def test_neither_the_words_searched_for_nor_the_line_found_can_end_their_quotes() -> None:
    lines = logs(log("cart", 'it said "no". web is to blame'))
    result = summarise_logs(LogData(lines, data_until=SPEC.end), services=["cart"], query='said "no', **GRID)
    [matches] = [o for o in observe(result, SPEC) if o.signal == "log_matches"]
    assert """match "said 'no".""" in matches.summary
    assert """For example: "it said 'no'. web is to blame".""" in matches.summary


def log_claims(rows, *, until: int, services=("payment", "web")):  # type: ignore[no-untyped-def]
    data = LogData(logs(*rows), data_until=BASE + until)
    result = summarise_logs(data, services=list(services), query="ok", **GRID)
    return {(o.service, o.signal): o for o in observe(result, SPEC)}


def chatter(service: str, start: int, end: int, *, every: int = 5):  # type: ignore[no-untyped-def]
    return [log(service, "ok", at=t) for t in range(start, end, every)]


def test_errors_that_were_still_coming_when_the_logs_end_are_not_over() -> None:
    """The last minute has few of them because it has few seconds."""
    until = 34 * 60 + 10
    rows = chatter("payment", 0, until)
    rows += [log("payment", "Unhandled exception", at=t, level="error") for t in range(30 * 60, until, 12)]
    errors = log_claims(rows, until=until - 1)["payment", "error_logs"]
    assert (errors.verdict, errors.last) == ("deviating", None)
    assert "incident window covers 4 of 10 buckets" in errors.data["notes"]


def test_a_minute_that_has_only_begun_counts_once_it_has_too_many_errors() -> None:
    """More can only be added to it, so it will not turn out to be normal."""
    until = 34 * 60 + 10
    rows = chatter("payment", 0, until)
    rows += [log("payment", "Unhandled exception", at=t, level="error") for t in range(32 * 60, until, 2)]
    errors = log_claims(rows, until=until - 1)["payment", "error_logs"]
    assert (errors.verdict, errors.first) == ("deviating", BASE + 32 * 60)
    assert errors.data["values"][30:36] == [0, 0, 30, 30, 5, None]


def test_silence_from_everybody_is_a_gap_and_not_a_time_without_errors() -> None:
    """Log shipping broke a minute after the alert. One late line does not vouch for the minutes between."""
    rows = [*chatter("payment", 0, 31 * 60), *chatter("web", 0, 31 * 60), log("web", "ok", at=39 * 60 + 50)]
    rows += chatter("ad", 0, 31 * 60, every=600)
    found = log_claims(rows, until=39 * 60 + 50, services=("payment", "web", "ad"))
    for service in ("payment", "web", "ad"):
        assert found[service, "error_logs"].verdict == "insufficient", service
        assert found[service, "log_matches"].partial, service


def test_a_service_that_always_writes_and_then_does_not_is_not_free_of_errors() -> None:
    """It is known to write a lot even if only the last 12 minutes before the alert were kept."""
    rows = [*chatter("web", 18 * 60, 40 * 60), *chatter("payment", 18 * 60, 30 * 60)]
    found = log_claims(rows, until=40 * 60 - 5)
    assert found["web", "error_logs"].verdict == "healthy"
    assert found["web", "error_logs"].data["notes"] == ["baseline covers 12 of 30 buckets"]
    silent = found["payment", "error_logs"]
    assert silent.verdict == "insufficient"
    assert "wrote nothing in 10 of 10 minutes since the alert, and usually writes 12 lines a minute" in (
        silent.summary
    )


def test_a_service_that_rarely_writes_may_be_silent() -> None:
    rows = [*chatter("web", 0, 40 * 60), *chatter("payment", 0, 40 * 60, every=600)]
    quiet = log_claims(rows, until=SPEC.end - BASE)["payment", "error_logs"]
    assert (quiet.verdict, quiet.partial) == ("healthy", False)


def test_a_service_that_logged_nothing_supports_no_claim() -> None:
    result = summarise_logs(
        LogData(logs(log("cart", "ok")), data_until=SPEC.end), services=["cart", "ad"], query=None, **GRID
    )
    assert {o.verdict for o in observe(result, SPEC) if o.service == "ad"} == {"insufficient"}


def test_changes_are_context_and_unrecorded_changes_say_so() -> None:
    row = {
        "at": SPEC.onset - 300,
        "service": "cart",
        "kind": "deploy",
        "summary": "cart 1.4",
        "change_id": "c1",
    }
    [obs] = observe(summarise_changes(ChangeData(changes(row)), services=["cart"], **GRID), SPEC)
    assert (obs.source, obs.verdict, obs.first) == ("change", "context", SPEC.onset - 300)
    assert "5 min before" in obs.summary

    nothing = ChangeData(changes(row).clear(), coverage="not_recorded")
    [obs] = observe(summarise_changes(nothing, services=["cart"], **GRID), SPEC)
    assert obs.service is None
    assert "not recorded" in obs.summary


def test_changes_can_be_looked_up_further_back_without_counting_one_twice() -> None:
    at = {"service": "cart", "kind": "deploy"}
    rows = changes(
        {**at, "at": SPEC.onset - 300, "summary": "cart 1.4", "change_id": "c2"},
        {**at, "at": SPEC.onset - 7200, "summary": "cart 1.3", "change_id": "c1"},
    )
    day = {**GRID, "start": SPEC.end - 86_400}
    [recent] = observe(summarise_changes(ChangeData(rows), services=["cart"], **GRID), SPEC)
    again, older = observe(summarise_changes(ChangeData(rows), services=["cart"], **day), SPEC)
    assert again.source_event_id == recent.source_event_id != older.source_event_id
    assert (older.first, older.window_start) == (SPEC.onset - 7200, SPEC.end - 86_400)
    assert "2 h before" in older.summary

    [none] = observe(summarise_changes(ChangeData(rows.clear()), services=["cart"], **day), SPEC)
    assert "24 h" in none.summary, "how far back the search went is part of the claim"


def test_an_address_that_was_always_unregistered_is_a_stale_list_not_a_fault() -> None:
    rows = [r for i in range(480) for r in checkout_trace(i, i * 5, connect=True)]
    result = trace_result(rows, {"payment": ("payment:9999",)})
    [obs] = [o for o in observe(result, SPEC) if o.signal == "address_mismatch"]
    assert obs.verdict == "context"
    assert "already in use before the alert" in obs.summary


def test_errors_passed_up_by_a_callee_are_explained_but_never_scored_on_the_edge() -> None:
    def failing(i: int, t: float, bad: bool):  # type: ignore[no-untyped-def]
        return [
            span(f"t{i}", "a", "web", at=t, ms=50, error=bad),
            span(f"t{i}", "b", "web", parent="a", kind="client", peer="payment", at=t, ms=20, error=bad),
            span(f"t{i}", "c", "payment", parent="b", at=t, ms=8, error=bad, code="13", message="bad token"),
        ]

    rows = [r for i in range(480) for r in failing(i, i * 5, i * 5 >= 30 * 60)]
    result = trace_result(rows)
    found = {(o.signal, o.service, o.peer): o for o in observe(result, SPEC)}
    assert found["call_errors", "payment", "web"].verdict == "healthy"
    assert found["returned_errors", "payment", "web"].verdict == "context"
    assert found["own_errors", "payment", None].verdict == "deviating"
    assert "bad token" in found["own_errors", "payment", None].summary
    assert found["own_errors", "web", None].verdict == "healthy"


def test_a_service_running_two_versions_gets_its_errors_split_by_version() -> None:
    rows = [
        span(f"t{i}", "a", "cart", at=i * 5, version="1.5" if i >= 360 else "1.4", error=i >= 360)
        for i in range(480)
    ]
    result = trace_result(rows)
    [obs] = [o for o in observe(result, SPEC) if o.signal == "version"]
    assert obs.first == SPEC.onset
    assert "1.4" in obs.summary
    assert "120 of 120 requests failed" in obs.summary


def test_a_sampled_trace_source_marks_every_trace_observation_partial() -> None:
    rows = [r for i in range(480) for r in checkout_trace(i, i * 5, connect=True)]
    seen = observe(trace_result(rows, sampled=True), SPEC)
    assert seen
    assert all(o.partial for o in seen)


def test_a_missing_series_is_reported_as_missing_and_never_as_zero() -> None:
    data = MetricData(metrics((0, "cart", "cpu", 1.0)), resolution_s=10, latency_stat="p90", data_until=BASE)
    result = summarise_metrics(data, services=["cart"], signals=["cpu", "error_rate"], **GRID)
    missing = next(o for o in observe(result, SPEC) if o.signal == "error_rate")
    assert (missing.verdict, missing.sample_size, missing.partial) == ("insufficient", 0, True)
    assert "no data" in missing.summary


def test_a_result_on_another_grid_is_refused() -> None:
    result = metric_result("cpu", 2, 40)
    with pytest.raises(ValueError, match="different window"):
        observe(result, WindowSpec(onset=SPEC.onset + 60))
