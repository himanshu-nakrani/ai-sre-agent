"""Traces from Jaeger's v3 API (docs/DECISIONS.md §10.4).

The window is read minute by minute, up to a number of whole traces each, because Jaeger cannot page and does
not say when it left something out. A minute that is full is reported as a sample.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, NotRequired, TypedDict
from urllib.parse import urlsplit

import polars as pl

from sre_agent.telemetry.backend import SpanData
from sre_agent.telemetry.live.names import MENTIONS_SWITCH, Names
from sre_agent.telemetry.live.source import Answer, Refusal, Source, each
from sre_agent.telemetry.records import SPANS, conform, through

US = 1_000_000
STEP = 60
SETTLE_S = 30  # the spans of a trace arrive seconds apart, and half a trace looks like calls nobody answered
MAX_TRACES = 200  # per minute; the demo shop makes about a hundred

# Kafka's consumers do their work on their own time, so each message is a request of its own. What a producer
# does belongs to the request it is part of.
_KINDS = {2: "server", 3: "client", 5: "server"}
_ERROR = 2
_ROW = pl.Schema({**SPANS, "named": pl.String(), "target": pl.String()})
_switch = re.compile(MENTIONS_SWITCH)
# The proxy also serves the operators' pages, Jaeger among them. What we ask is not what customers ask.
_operators = re.compile(r"/(jaeger|grafana|feature|flagservice|loadgen|telemetry|opamp|otlp-http)(/|$)")


class _Attribute(TypedDict):
    key: str
    value: NotRequired[dict[str, Any]]


class _Status(TypedDict):
    code: NotRequired[int]
    message: NotRequired[str]


class _Event(TypedDict):
    attributes: NotRequired[list[_Attribute]]


class _Span(TypedDict):
    """OTLP leaves out whatever is zero or empty."""

    traceId: str
    spanId: str
    parentSpanId: NotRequired[str]
    name: NotRequired[str]
    kind: NotRequired[int]
    startTimeUnixNano: int
    endTimeUnixNano: int
    attributes: NotRequired[list[_Attribute]]
    status: NotRequired[_Status]
    events: NotRequired[list[_Event]]


class _Scope(TypedDict):
    spans: NotRequired[list[_Span]]


class _Resource(TypedDict):
    attributes: NotRequired[list[_Attribute]]


class _ResourceSpans(TypedDict):
    resource: NotRequired[_Resource]
    scopeSpans: NotRequired[list[_Scope]]


class _Result(Answer):
    resourceSpans: list[_ResourceSpans]


class _Traces(Answer):
    result: _Result


class Jaeger:
    def __init__(self, source: Source, names: Names, clock: Callable[[], float]) -> None:
        self._source = source
        self._names = names
        self._clock = clock

    async def spans(self, services: Sequence[str], start: int, end: int) -> SpanData:
        until = min(end, int(self._clock()) - SETTLE_S)
        minutes = await each(self._minute(at, min(at + STEP, until)) for at in range(start, until, STEP))
        rows = pl.concat([_ROW.to_frame(), *(rows for rows, _ in minutes)])
        frame = await asyncio.to_thread(_with_peers, rows)
        newest = frame["start_us"].max()
        return SpanData(
            frame=through(frame, services),
            data_until=newest // US if isinstance(newest, int) else None,
            sampled=any(full for _, full in minutes),
        )

    async def _minute(self, start: int, end: int) -> tuple[pl.DataFrame, bool]:
        """Every trace with a span in the minute, whole, and whether there may have been more of them."""
        window = {
            "query.startTimeMin": _rfc3339(start),
            "query.startTimeMax": _rfc3339(end),
            "query.searchDepth": MAX_TRACES,
        }
        try:
            answer = await self._source.ask(_Traces, "GET", "/api/v3/traces", params=window)
        except Refusal as e:
            if e.status == 404 and b"No traces found" in e.body:
                return _ROW.to_frame(), False
            raise
        return await asyncio.to_thread(self._rows, answer)

    def _rows(self, answer: _Traces) -> tuple[pl.DataFrame, bool]:
        rows: list[tuple[Any, ...]] = []
        seen: set[str] = set()
        ours: set[str] = set()
        for group in answer.result.resourceSpans:
            about = _attributes(group.get("resource"))
            service = self._names.resolve(about.get("service.name"))
            for span in (span for scope in group.get("scopeSpans", ()) for span in scope.get("spans", ())):
                seen.add(span["traceId"])
                has = _attributes(span)
                if _operators.match(urlsplit(has.get("http.url") or has.get("url.path") or "").path):
                    ours.add(span["traceId"])
                if service and (row := self._row(service, about.get("service.version"), span, has)):
                    rows.append(row)
        frame = pl.DataFrame(rows, schema=_ROW, orient="row")
        return frame.filter(~pl.col("trace_id").is_in(ours)), len(seen) >= MAX_TRACES

    def _row(
        self, service: str, version: str | None, span: _Span, has: Mapping[str, str]
    ) -> tuple[Any, ...] | None:
        """One span, or None when it is about the fault switches."""
        kind = _KINDS.get(span.get("kind", 0), "internal")
        name = span.get("name", "")
        address = _address(has)
        targets = list(_targets(has, address)) if kind == "client" else []
        if _switch.search(" ".join((name, *targets, has.get("url.full", ""), has.get("http.url", "")))) or (
            kind == "client" and any("feature_flag" in key for key in has)
        ):
            return None
        status = span.get("status", {})
        failed = status.get("code") == _ERROR or has.get("error") == "true"
        said = (status.get("message") or _exception(span)) if failed else None
        path = has.get("http.route") if kind == "server" else None
        method = has.get("http.request.method") or has.get("http.method")
        return (
            span["traceId"],
            span["spanId"],
            span.get("parentSpanId") or None,
            service,
            kind,
            name,
            None,  # the peer: who answered is only known once the whole trace is
            address,
            span["startTimeUnixNano"] // 1000,
            max(0, span["endTimeUnixNano"] - span["startTimeUnixNano"]) // 1000,
            failed,
            _first(has, *_CODES),
            None if said and _switch.search(said) else said,
            f"{method} {path}" if method and path else path,
            version,
            next((s for t in targets if (s := self._names.resolve(t) or self._names.reached_at(t))), None),
            targets[0] if targets else None,
        )


_CODES = (
    "rpc.response.status_code",
    "rpc.grpc.status_code",
    "grpc.status_code",
    "http.response.status_code",
    "http.status_code",
)


def _with_peers(rows: pl.DataFrame) -> pl.DataFrame:
    """Say whom each client span called.

    The service that answered is known from its own span. When nobody did, the call is named by its target,
    and a target that is no service name, like ``oteldemo.PaymentService``, by who answers it at other times.
    """
    spans = rows.unique(["trace_id", "span_id"], maintain_order=True)  # neighbouring minutes share traces
    answers = (
        spans.filter((pl.col("kind") == "server") & pl.col("parent_id").is_not_null())
        .group_by("trace_id", pl.col("parent_id").alias("span_id"))
        .agg(pl.col("service").min().alias("answered_by"))
    )
    spans = spans.join(answers, on=["trace_id", "span_id"], how="left", maintain_order="left")
    known = (
        spans.filter((pl.col("kind") == "client") & pl.col("answered_by").is_not_null())
        .drop_nulls("target")
        .group_by("target")
        .agg(pl.col("answered_by").n_unique().alias("n"), pl.col("answered_by").min().alias("usually"))
        .filter(pl.col("n") == 1)
        .drop("n")
    )
    spans = spans.join(known, on="target", how="left", maintain_order="left").with_columns(
        pl.when(pl.col("kind") == "client")
        .then(pl.coalesce("answered_by", "named", "usually"))
        .alias("peer_service")
    )
    return conform(spans, SPANS)


def _attributes(of: Mapping[str, Any] | None) -> dict[str, str]:
    """OTLP wraps each value in its type. Lists and maps are of no use here."""
    out: dict[str, str] = {}
    for one in (of or {}).get("attributes", ()):
        for value in one.get("value", {}).values():
            if isinstance(value, bool):
                out[one["key"]] = str(value).lower()
            elif isinstance(value, str | int | float):
                out[one["key"]] = str(value)
    return out


def _first(has: Mapping[str, str], *keys: str) -> str | None:
    return next((has[key] for key in keys if has.get(key)), None)


def _targets(has: Mapping[str, str], address: str | None) -> Iterator[str]:
    """What the caller says it called, the most telling first."""
    for key in ("service.peer.name", "peer.service", "rpc.service"):
        if has.get(key):
            yield has[key]
    if (method := has.get("rpc.method", "")).count("/") == 1:  # the current form: package.Service/Method
        yield method.partition("/")[0]
    for key in ("upstream_cluster.name", "upstream_cluster"):  # Envoy
        if has.get(key):
            yield has[key]
    if address:
        yield address
        yield address.rpartition(":")[0]


def _address(has: Mapping[str, str]) -> str | None:
    """``host:port`` as the caller wrote it. An IP address is no name: it changes with every new container."""
    host = _first(has, "server.address", "net.peer.name")
    port = _first(has, "server.port", "net.peer.port")
    if not host or not port:
        return None
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return f"{host}:{port}"
    return None


def _exception(span: _Span) -> str | None:
    for event in span.get("events", ()):
        if message := _attributes(event).get("exception.message"):
            return message
    return None


def _rfc3339(at: int) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
