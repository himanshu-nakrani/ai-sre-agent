"""What the four read-only tools return. Bounded summaries that survive a JSON round trip."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

Counts = list[int]
Values = list[float | None]
FailureKind = Literal["connection", "timeout", "application"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ToolResult(_Model):
    """Every array in a result has one entry per bucket: ``start + i * step``."""

    start: int
    end: int
    step: int
    data_until: int | None


class MetricSeries(_Model):
    service: str
    signal: str
    stat: str
    unit: str
    values: Values
    samples: Counts


class MissingSeries(_Model):
    service: str
    signal: str


class MetricWindow(ToolResult):
    resolution_s: int
    series: list[MetricSeries]
    missing: list[MissingSeries]


class Failure(_Model):
    kind: FailureKind
    code: str | None
    message: str | None
    count: int
    first: int
    last: int


class AddressUse(_Model):
    address: str
    calls: int
    first: int
    last: int


class CallPath(_Model):
    caller: str
    callee: str
    callee_traced: bool  # False: this service never emits server spans, so their absence means nothing
    calls: Counts
    errors: Counts  # errors that started on this edge
    passed_up: Counts  # errors the callee returned
    unmatched: Counts  # calls with no server span
    latency_p95_ms: Values
    gap_p95_ms: Values  # client time minus server time
    gap_samples: Counts
    failures: list[Failure]
    unknown_addresses: list[AddressUse]


class VersionUse(_Model):
    version: str
    requests: int
    errors: int
    first: int
    last: int


class ServiceSpans(_Model):
    service: str
    requests: Counts
    own_errors: Counts  # errors with no failing downstream call to explain them
    own_p95_ms: Values  # server time minus time waiting on downstream calls
    own_time_known: bool  # False when some calls lost their parent span
    failures: list[Failure]
    versions: list[VersionUse]


class RouteUse(_Model):
    service: str
    route: str
    requests: Counts
    errors: Counts
    latency_p95_ms: Values


class ExemplarSpan(_Model):
    span_id: str
    parent_id: str | None
    service: str
    kind: str
    operation: str
    peer: str | None
    offset_ms: float
    duration_ms: float
    error: bool
    code: str | None
    message: str | None


class Exemplar(_Model):
    trace_id: str
    start: int
    duration_ms: float
    error: bool
    spans: list[ExemplarSpan]


class TraceSample(ToolResult):
    traces: int
    spans: int
    sampled: bool
    paths: list[CallPath]
    services: list[ServiceSpans]
    routes: list[RouteUse]
    exemplars: list[Exemplar]


class LogTemplate(_Model):
    kind: Literal["own", "dependency", "match"]
    template: str
    example: str
    count: int
    first: int
    last: int
    mentions: list[str]


class LogService(_Model):
    service: str
    lines: Counts
    own_failures: Counts
    dependency_failures: Counts  # the writer reports that something it called failed
    matches: Counts | None
    templates: list[LogTemplate]


class LogSearch(ToolResult):
    query: str | None
    truncated: bool
    services: list[LogService]


class Change(_Model):
    change_id: str
    at: int
    service: str
    kind: str
    summary: str
    version: str | None


class ChangeList(ToolResult):
    coverage: Literal["recorded", "not_recorded"]
    changes: list[Change]
