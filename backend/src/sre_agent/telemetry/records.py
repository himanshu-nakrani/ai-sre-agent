"""The one shape telemetry takes once an adapter has normalised it. Replay and live agree here."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from types import MappingProxyType

import polars as pl

SIGNALS = ("error_rate", "latency", "cpu", "memory", "disk_io", "sockets", "request_rate")

UNITS: Mapping[str, str] = MappingProxyType(
    {
        "error_rate": "fraction of requests",
        "latency": "ms",
        "cpu": "% of one core",
        "memory": "bytes",
        "disk_io": "bytes/s",
        "sockets": "open sockets",
        "request_rate": "requests/s",
    }
)

METRICS = pl.Schema(
    {
        "ts": pl.Int64(),  # epoch seconds
        "service": pl.String(),
        "signal": pl.String(),
        "value": pl.Float64(),
    }
)

SPANS = pl.Schema(
    {
        "trace_id": pl.String(),
        "span_id": pl.String(),
        "parent_id": pl.String(),
        "service": pl.String(),
        "kind": pl.String(),  # server | client | internal
        "operation": pl.String(),
        "peer_service": pl.String(),  # who a client span called
        "peer_address": pl.String(),  # the address it dialled, when recorded
        "start_us": pl.Int64(),
        "duration_us": pl.Int64(),
        "error": pl.Boolean(),  # null: nobody recorded it. A span that ended without an error is false.
        "status_code": pl.String(),  # gRPC name or HTTP status
        "status_message": pl.String(),
        "route": pl.String(),
        "version": pl.String(),
    }
)

LOGS = pl.Schema(
    {
        "ts_us": pl.Int64(),
        "service": pl.String(),
        "level": pl.String(),
        "message": pl.String(),
        "trace_id": pl.String(),
    }
)

CHANGES = pl.Schema(
    {
        "at": pl.Int64(),
        "service": pl.String(),
        "kind": pl.String(),  # deploy | config | restart | scale
        "summary": pl.String(),
        "version": pl.String(),
        "change_id": pl.String(),
    }
)


def conform(frame: pl.DataFrame, schema: pl.Schema) -> pl.DataFrame:
    """Select exactly the schema's columns, adding absent ones as nulls. Absent never becomes zero."""
    return frame.select(
        (pl.col(name) if name in frame.columns else pl.lit(None)).cast(dtype).alias(name)
        for name, dtype in schema.items()
    )


def through[Frame: (pl.DataFrame, pl.LazyFrame)](spans: Frame, services: Sequence[str]) -> Frame:
    """The whole traces in which one of the services was called or wrote a span.

    A service that nobody could reach wrote nothing, so the calls to it count as well.
    """
    ours = pl.col("service").is_in(list(services)) | pl.col("peer_service").is_in(list(services))
    return spans.join(spans.filter(ours).select("trace_id").unique(), on="trace_id", how="semi")
