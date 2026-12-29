"""Small builders for hand-written telemetry. Times are seconds relative to a base; durations are ms."""

from __future__ import annotations

from typing import Any

import polars as pl

from sre_agent.telemetry.records import CHANGES, LOGS, METRICS, SPANS, conform

BASE = 1_700_000_040


def span(
    trace: str,
    span_id: str,
    service: str,
    *,
    parent: str | None = None,
    kind: str = "server",
    at: float = 0,
    ms: float = 10,
    peer: str | None = None,
    error: bool = False,
    code: str | None = None,
    message: str | None = None,
    address: str | None = None,
    route: str | None = None,
    version: str | None = None,
    operation: str = "op",
) -> dict[str, Any]:
    return {
        "trace_id": trace,
        "span_id": span_id,
        "parent_id": parent,
        "service": service,
        "kind": kind,
        "operation": operation,
        "peer_service": peer,
        "peer_address": address,
        "start_us": int((BASE + at) * 1_000_000),
        "duration_us": int(ms * 1000),
        "error": error,
        "status_code": code,
        "status_message": message,
        "route": route,
        "version": version,
    }


def spans(*rows: dict[str, Any]) -> pl.DataFrame:
    return conform(pl.DataFrame(list(rows), infer_schema_length=None), SPANS)


def log(service: str, message: str, *, at: float = 0, level: str | None = "info") -> dict[str, Any]:
    return {"ts_us": int((BASE + at) * 1_000_000), "service": service, "level": level, "message": message}


def logs(*rows: dict[str, Any]) -> pl.DataFrame:
    return conform(pl.DataFrame(list(rows), infer_schema_length=None), LOGS)


def metrics(*rows: tuple[int, str, str, float | None]) -> pl.DataFrame:
    frame = pl.DataFrame(
        [{"ts": BASE + t, "service": s, "signal": g, "value": v} for t, s, g, v in rows],
        infer_schema_length=None,
    )
    return conform(frame, METRICS)


def changes(*rows: dict[str, Any]) -> pl.DataFrame:
    return conform(pl.DataFrame(list(rows), infer_schema_length=None), CHANGES)
