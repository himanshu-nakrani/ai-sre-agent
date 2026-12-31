"""Spans the way Jaeger's v3 API writes them: OTLP as JSON, where whatever is zero or empty is left out."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from tests.telemetry.live.sources import START

INTERNAL, SERVER, CLIENT, PRODUCER, CONSUMER = 1, 2, 3, 4, 5
OK, ERROR = 1, 2


def attributes(has: Mapping[str, Any]) -> list[dict[str, Any]]:
    def typed(value: Any) -> dict[str, Any]:
        if isinstance(value, bool):
            return {"boolValue": value}
        if isinstance(value, int):
            return {"intValue": str(value)}  # 64-bit numbers are text in OTLP's JSON
        return {"stringValue": value}

    return [{"key": key, "value": typed(value)} for key, value in has.items()]


def span(
    trace: str,
    span_id: str,
    kind: int,
    *,
    parent: str | None = None,
    name: str = "op",
    at: float = 0,
    ms: float = 10,
    status: int | None = None,
    message: str | None = None,
    has: Mapping[str, Any] | None = None,
    events: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    begin = int((START + at) * 1_000_000) * 1000
    said = {k: v for k, v in {"code": status, "message": message}.items() if v}
    full = {
        "traceId": trace,
        "spanId": span_id,
        "parentSpanId": parent,
        "name": name,
        "kind": kind,
        "startTimeUnixNano": str(begin),
        "endTimeUnixNano": str(begin + int(ms * 1_000_000)),
        "attributes": attributes(has or {}),
        "events": [{"name": "event", "attributes": attributes(e)} for e in events],
        "status": said,
    }
    return {key: value for key, value in full.items() if value or key == "status"}


def answer(*services: tuple[str, Sequence[dict[str, Any]]], version: str | None = None) -> dict[str, Any]:
    about = {"service.version": version} if version else {}
    return {
        "result": {
            "resourceSpans": [
                {
                    "resource": {"attributes": attributes({"service.name": name, **about})},
                    "scopeSpans": [{"scope": {}, "spans": list(spans)}],
                }
                for name, spans in services
            ]
        }
    }
