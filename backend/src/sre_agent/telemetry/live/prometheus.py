"""Metrics from Prometheus, as the collector of the OpenTelemetry Demo writes them (docs/DECISIONS.md §10.4).

Request metrics come from the span metrics connector, resource metrics from the container runtime. Most reach
Prometheus once a minute, which is why every counter is read with ``anchored``: a plain ``rate`` over one
minute would find a single sample and return nothing.
"""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

import polars as pl

from sre_agent.telemetry.backend import MetricData
from sre_agent.telemetry.live.names import Names
from sre_agent.telemetry.live.source import READ_TIMEOUT_S, Answer, Source, each
from sre_agent.telemetry.records import METRICS

log = logging.getLogger(__name__)

STEP = 60
SETTLE_S = 30  # the newest minute may not have arrived in full, and half a minute looks like a drop
MIN_REQUESTS = 10  # below this, a minute's error rate or p95 is one or two unlucky requests

_SERVED = '{span_kind="SPAN_KIND_SERVER"}[1m] anchored'
_CALLS = f"sum by (service_name, status_code) (increase(traces_span_metrics_calls_total{_SERVED}))"
_LATENCY = (
    "histogram_quantile(0.95, sum by (service_name, le) "
    f"(rate(traces_span_metrics_duration_milliseconds_bucket{_SERVED})))"
)
_FAILED = "STATUS_CODE_ERROR"
_STATUSES = frozenset({"STATUS_CODE_UNSET", "STATUS_CODE_OK", _FAILED})
_FROM_CALLS = frozenset({"error_rate", "latency", "request_rate"})

type _Points = dict[tuple[str, int], float]  # (service, start of the minute) -> value


@dataclass(frozen=True, slots=True)
class _Resource:
    label: str  # which label names the service
    queries: tuple[str, ...]  # their results are added


def _resources(namespace: str | None) -> Mapping[str, _Resource]:
    if namespace is None:  # docker_stats: CPU time in nanoseconds, and nothing about open sockets
        queries = {
            "cpu": "rate(container_cpu_usage_nanoseconds_total[1m] anchored) / 1e7",
            "memory": "avg_over_time(container_memory_usage_total_bytes[1m])",
            "disk_io": "rate(container_blockio_io_service_bytes_recursive_total"
            '{operation=~"read|write"}[1m] anchored)',
        }
        return {
            signal: _Resource("container_name", (f"sum by (container_name) ({query})",))
            for signal, query in queries.items()
        }
    # The kubelet reports pods, by service. Disk and sockets are only in cAdvisor, by container.
    pods = f'{{k8s_namespace_name="{namespace}"}}[1m]'
    containers = f'{{namespace="{namespace}",container!=""}}'
    return {
        "cpu": _Resource(
            "service_name",
            (f"100 * sum by (service_name) (rate(k8s_pod_cpu_time_seconds_total{pods} anchored))",),
        ),
        "memory": _Resource(
            "service_name",
            (f"sum by (service_name) (avg_over_time(k8s_pod_memory_working_set_bytes{pods}))",),
        ),
        "disk_io": _Resource(
            "container",
            (
                f"sum by (container) (rate(container_fs_reads_bytes_total{containers}[1m] anchored))",
                f"sum by (container) (rate(container_fs_writes_bytes_total{containers}[1m] anchored))",
            ),
        ),
        # cAdvisor sets its own times, so a window of one minute is sometimes empty.
        "sockets": _Resource(
            "container", (f"sum by (container) (avg_over_time(container_sockets{containers}[2m]))",)
        ),
    }


class _Series(Answer):
    metric: dict[str, str]
    values: list[tuple[int, float]]  # the time a minute ends, and its value


class _Data(Answer):
    resultType: Literal["matrix"]
    result: list[_Series]


class _Range(Answer):
    status: Literal["success"]
    data: _Data
    warnings: tuple[str, ...] = ()


class Prometheus:
    def __init__(
        self, source: Source, names: Names, clock: Callable[[], float], namespace: str | None = None
    ) -> None:
        self._source = source
        self._names = names
        self._clock = clock
        self._resources = _resources(namespace)

    async def metrics(
        self, services: Sequence[str], signals: Sequence[str], start: int, end: int
    ) -> MetricData:
        queries: dict[str, tuple[str, ...]] = {
            s: r.queries for s, r in self._resources.items() if s in signals
        }
        if _FROM_CALLS.intersection(signals):
            queries["calls"] = (_CALLS,)
        if "latency" in signals:
            queries["latency"] = (_LATENCY,)
        asked = [(name, query) for name, several in queries.items() for query in several]
        until = min(end, int(self._clock()) - SETTLE_S)
        found: dict[str, list[list[_Series]]] = defaultdict(list)
        for (name, _), series in zip(
            asked, await each(self._range(query, start, until) for _, query in asked), strict=True
        ):
            found[name].append(series)

        points: dict[str, _Points] = {}
        if "calls" in found:
            [calls] = found["calls"]
            total, failed = self._calls(calls)
            enough = {key for key, n in total.items() if n >= MIN_REQUESTS}
            points["request_rate"] = {key: n / STEP for key, n in total.items()}
            points["error_rate"] = {key: failed.get(key, 0.0) / total[key] for key in enough}
            if "latency" in found:
                [latency] = found["latency"]
                slowest = self._by_service(latency, "service_name", max)
                points["latency"] = {key: ms for key, ms in slowest.items() if key in enough}
        for signal, resource in self._resources.items():
            if signal in found:
                points[signal] = _added([self._by_service(s, resource.label, sum) for s in found[signal]])

        rows = [
            (minute, service, signal, value)
            for signal in signals
            for (service, minute), value in points.get(signal, {}).items()
            if service in services
        ]
        ends = [
            at for several in found.values() for series in several for one in series for at, _ in one.values
        ]
        return MetricData(
            frame=pl.DataFrame(rows, schema=METRICS, orient="row"),
            resolution_s=STEP,
            latency_stat="p95",
            data_until=max(ends, default=None),
        )

    async def _range(self, query: str, start: int, until: int) -> list[_Series]:
        """A value stamped ``t`` describes the minute that ends at ``t``, so we ask from the first end on."""
        if until < start + STEP:
            return []
        answer = await self._source.ask(
            _Range,
            "POST",
            "/api/v1/query_range",
            data={
                "query": query,
                "start": start + STEP,
                "end": until,
                "step": STEP,
                "timeout": f"{READ_TIMEOUT_S:g}s",
            },
        )
        if answer.warnings:
            log.warning("%s warned: %s", self._source.name, answer.warnings[0][:300])
            raise self._source.failed("answered with a warning, so the result may not be whole")
        return answer.data.result

    def _calls(self, series: Sequence[_Series]) -> tuple[_Points, _Points]:
        if {one.metric.get("status_code") for one in series} - _STATUSES:
            # An error status under another name would read as a service without errors.
            raise self._source.failed("reports span statuses that are not known here")
        failed = [one for one in series if one.metric["status_code"] == _FAILED]
        return self._by_service(series, "service_name", sum), self._by_service(failed, "service_name", sum)

    def _by_service(
        self, series: Sequence[_Series], label: str, combine: Callable[[list[float]], float]
    ) -> _Points:
        """Finite values only: a quantile over no requests is NaN, which is no measurement."""
        values: dict[tuple[str, int], list[float]] = defaultdict(list)
        for one in series:
            if service := self._names.resolve(one.metric.get(label)):
                for at, value in one.values:
                    if math.isfinite(value):
                        values[service, at - STEP].append(value)
        return {key: combine(several) for key, several in values.items()}


def _added(parts: Sequence[_Points]) -> _Points:
    """Where every part has a value. Reads without writes would look like a drop."""
    return {key: sum(part[key] for part in parts) for key in set.intersection(*(set(p) for p in parts))}
