"""Metrics as the collector of the demo shop writes them, asked for minute by minute."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

import httpx
import pytest

from sre_agent.telemetry.backend import MetricData, SourceUnavailable
from sre_agent.telemetry.live.names import Names
from sre_agent.telemetry.live.prometheus import Prometheus
from sre_agent.telemetry.records import SIGNALS
from tests.telemetry.live.sources import SHOP, START, Fake, at

MINUTES = [START + 60 * i for i in range(1, 4)]  # the ends of the first three minutes

Rows = Sequence[tuple[Mapping[str, str], list[Any]]]


def matrix(rows: Rows, **more: Any) -> dict[str, Any]:
    """Prometheus writes every value as text. None leaves the minute out."""
    return {
        "status": "success",
        "data": {
            "resultType": "matrix",
            "result": [
                {
                    "metric": dict(labels),
                    "values": [[t, str(v)] for t, v in zip(MINUTES, values, strict=False) if v is not None],
                }
                for labels, values in rows
            ],
        },
        **more,
    }


def calls(service: str, status: str, *values: Any) -> tuple[Mapping[str, str], list[Any]]:
    return {"service_name": service, "status_code": f"STATUS_CODE_{status}"}, list(values)


def shop(**by_metric: Rows) -> Callable[[dict[str, str]], Any]:
    """Answer a query by the metric it reads; any part of the metric's name will do."""

    def answer(asked: dict[str, str]) -> Any:
        return matrix(next((rows for part, rows in by_metric.items() if part in asked["query"]), []))

    return answer


async def read(
    fake: Fake, *signals: str, now: float = START + 3600, namespace: str | None = None, minutes: int = 3
) -> MetricData:
    adapter = Prometheus(fake.source, Names(SHOP), at(now), namespace)
    return await adapter.metrics(["checkout", "payment"], signals or SIGNALS, START, START + 60 * minutes)


def values(data: MetricData, service: str, signal: str) -> list[tuple[int, float]]:
    rows = data.frame.filter(service=service, signal=signal).sort("ts")
    return [(ts - START, value) for ts, value in rows.select("ts", "value").iter_rows()]


async def test_errors_and_traffic_come_from_the_calls_of_each_minute() -> None:
    fake = Fake(
        shop(
            calls_total=[calls("checkout", "UNSET", 60, 45, 30), calls("checkout", "ERROR", None, 15, "3e1")]
        )
    )
    data = await read(fake, "error_rate", "request_rate")

    # A point stands for the minute it starts; Prometheus stamps the minute's end.
    assert values(data, "checkout", "error_rate") == [(0, 0.0), (60, 0.25), (120, 0.5)]
    assert values(data, "checkout", "request_rate") == [(0, 1.0), (60, 1.0), (120, 1.0)]
    assert (data.resolution_s, data.latency_stat, data.data_until) == (60, "p95", START + 180)


async def test_a_handful_of_requests_says_nothing_about_errors_or_latency() -> None:
    fake = Fake(
        shop(
            calls_total=[calls("payment", "UNSET", 5, 9, 10), calls("payment", "ERROR", 4, 1, 0)],
            duration_milliseconds=[({"service_name": "payment"}, [2000, 90, 80])],
        )
    )
    data = await read(fake, "error_rate", "latency", "request_rate")

    assert values(data, "payment", "error_rate") == [(60, 0.1), (120, 0.0)]
    assert values(data, "payment", "latency") == [(60, 90.0), (120, 80.0)]
    assert [n for _, n in values(data, "payment", "request_rate")] == pytest.approx(
        [9 / 60, 10 / 60, 10 / 60]
    )


async def test_a_minute_without_a_measurement_stays_empty() -> None:
    """A quantile over no requests is NaN. That is no measurement, and certainly no latency of zero."""
    fake = Fake(
        shop(
            calls_total=[calls("payment", "UNSET", 60, 60, 60)],
            duration_milliseconds=[({"service_name": "payment"}, ["NaN", 80, "+Inf"])],
        )
    )
    assert values(await read(fake, "latency"), "payment", "latency") == [(60, 80.0)]


async def test_other_services_and_the_switches_are_left_out() -> None:
    fake = Fake(
        shop(
            calls_total=[calls(s, "UNSET", 60) for s in ("payment", "frontend", "kafka", "flagd", "checkout")]
        )
    )
    data = await read(fake, "request_rate")
    assert set(data.frame["service"]) == {"checkout", "payment"}  # what was asked for
    assert "flagd" not in str(data)


async def test_no_service_name_reaches_a_query() -> None:
    fake = Fake(shop())
    await read(fake, *SIGNALS, namespace="otel-demo")
    assert len(fake.asked) == 7  # calls, latency, CPU, memory, reads, writes, sockets
    assert not any("payment" in one["query"] or "checkout" in one["query"] for one in fake.asked)


async def test_the_question_covers_whole_minutes_up_to_what_has_settled() -> None:
    fake = Fake(shop(calls_total=[calls("payment", "UNSET", 60)]))
    await read(fake, "request_rate")
    [asked] = fake.asked
    assert (int(asked["start"]), int(asked["end"]), asked["step"]) == (START + 60, START + 180, "60")

    fake = Fake(shop())
    await read(fake, "request_rate", now=START + 60 + 31, minutes=30)
    assert int(fake.asked[0]["end"]) == START + 61  # thirty seconds ago

    fake = Fake(shop())
    data = await read(fake, "request_rate", now=START + 60)
    assert fake.asked == []  # not one whole minute yet
    assert data.frame.is_empty()
    assert data.data_until is None


async def test_on_compose_resources_come_from_docker_and_there_are_no_sockets() -> None:
    fake = Fake(
        shop(
            cpu_usage_nanoseconds=[({"container_name": "payment"}, [7.5, 8, 9])],
            memory_usage=[({"container_name": "payment"}, [1e8, 1e8, "1.5e+08"])],
            blockio=[({"container_name": "payment"}, [0, 0, 4096])],
        )
    )
    data = await read(fake, "cpu", "memory", "disk_io", "sockets")

    assert values(data, "payment", "cpu") == [(0, 7.5), (60, 8.0), (120, 9.0)]
    assert values(data, "payment", "memory")[-1] == (120, 1.5e8)
    assert values(data, "payment", "disk_io")[-1] == (120, 4096.0)
    assert values(data, "payment", "sockets") == []
    assert len(fake.asked) == 3


async def test_on_kubernetes_they_come_from_the_kubelet_and_cadvisor() -> None:
    fake = Fake(
        shop(
            k8s_pod_cpu=[({"service_name": "payment"}, [5, 5, 5])],
            container_fs_reads=[({"container": "payment"}, [100, 100, 100])],
            container_fs_writes=[({"container": "payment"}, [None, 50, 50])],
            container_sockets=[({"container": "payment"}, [12, 12, 13])],
        )
    )
    data = await read(fake, "cpu", "disk_io", "sockets", namespace="otel-demo")

    assert values(data, "payment", "cpu")[0] == (0, 5.0)
    # Reads without the writes of the same minute would look like a drop.
    assert values(data, "payment", "disk_io") == [(60, 150.0), (120, 150.0)]
    assert values(data, "payment", "sockets")[-1] == (120, 13.0)
    assert all(
        'namespace="otel-demo"' in one["query"] or "k8s_namespace_name" in one["query"] for one in fake.asked
    )


async def test_an_error_status_under_a_new_name_is_not_taken_for_health() -> None:
    fake = Fake(
        shop(
            calls_total=[
                calls("payment", "UNSET", 60),
                ({"service_name": "payment", "status_code": "Error"}, [9]),
            ]
        )
    )
    with pytest.raises(SourceUnavailable, match="statuses that are not known here"):
        await read(fake, "error_rate")


async def test_a_result_with_a_warning_may_be_half_a_result() -> None:
    fake = Fake(lambda _: matrix([calls("payment", "UNSET", 60)], warnings=["10.0.0.3: store is down"]))
    with pytest.raises(SourceUnavailable, match="warning") as failed:
        await read(fake, "request_rate")
    assert "10.0.0.3" not in str(failed.value)


@pytest.mark.parametrize(
    "answer",
    [
        {"status": "error", "errorType": "timeout", "error": "query timed out"},
        {"status": "success", "data": {"resultType": "vector", "result": []}},
        {"status": "success", "data": {"resultType": "matrix", "result": None}},
        httpx.Response(422, json={"status": "error", "errorType": "execution", "error": "too many samples"}),
    ],
)
async def test_an_error_is_never_an_empty_result(answer: Any) -> None:
    with pytest.raises(SourceUnavailable):
        await read(Fake(lambda _: answer), "request_rate")


async def test_one_failing_query_fails_the_whole_window() -> None:
    """CPU without errors would show a service that looks fine."""

    def answer(asked: dict[str, str]) -> Any:
        return httpx.Response(503) if "duration" in asked["query"] else matrix([])

    with pytest.raises(SourceUnavailable):
        await read(Fake(answer), *SIGNALS)
