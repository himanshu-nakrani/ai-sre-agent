"""Log lines the way the collector of the demo shop stores them in OpenSearch."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from tests.telemetry.live.sources import START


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
