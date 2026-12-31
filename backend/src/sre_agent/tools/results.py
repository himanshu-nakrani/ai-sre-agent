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
    per_bucket: Counts
    first: int
    last: int


class AddressUse(_Model):
    address: str
    calls: int
    judged: int  # calls that recorded whether they failed
    failed: int  # of those, the ones that failed on their way there
    first: int
    last: int


class CallPath(_Model):
    caller: str
    callee: str
    callee_traced: bool  # False: none of these calls has a server span, so the absence of one means nothing
    calls: Counts
    judged: Counts  # calls that recorded whether they failed
    errors: Counts  # failures that started on this edge
    passed_up: Counts  # failures that the callee returned, or caused by answering too late
    unmatched: Counts  # calls with no server span
    latency_p95_ms: Values  # how long the caller waited
    unmatched_p95_ms: Values  # the same for calls with no server span
    gap_p95_ms: Values  # client time minus server time, for the same calls
    gap_samples: Counts
    failures: list[Failure]
    unknown_addresses: list[AddressUse]


class VersionUse(_Model):
    version: str
    requests: int
    judged: int  # requests that recorded whether they failed
    errors: int  # of those, the ones that failed inside this service
    first: int
    last: int


class CallerWork(_Model):
    """What a service did with the requests of one caller."""

    caller: str
    requests: Counts
    judged: Counts
    own_errors: Counts
    own_p95_ms: Values


class ServiceSpans(_Model):
    service: str
    requests: Counts
    judged: Counts  # requests that recorded whether they failed
    own_errors: Counts  # errors with no failing downstream call to explain them
    unlinked_failures: Counts  # failed calls that lost their parent span: each may explain one more error
    own_p95_ms: Values  # server time minus time waiting on downstream calls
    own_time_known: bool  # False when too many calls lost their parent span
    calls_made: int
    calls_unlinked: int
    callers: list[CallerWork]
    failures: list[Failure]
    versions: list[VersionUse]


class UntracedService(_Model):
    """A service that was asked about, and whose own work no trace shows."""

    service: str
    spans: int  # what it did record, none of it a request that it handled
    calls: int  # calls to it, recorded by its callers


class RouteUse(_Model):
    service: str
    route: str
    requests: Counts
    judged: Counts  # requests that recorded whether they failed
    errors: Counts
    latency_p95_ms: Values


class OutsideCalls(_Model):
    """Calls from a service to something that is no service of the inventory, or that nobody named."""

    service: str
    address: str | None
    operation: str | None  # what the calls did, when no address was recorded
    requests: Counts
    judged: Counts  # requests that recorded whether they failed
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
    untraced: list[UntracedService]
    routes: list[RouteUse]
    outside: list[OutsideCalls]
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
