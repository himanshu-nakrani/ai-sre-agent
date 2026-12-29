"""The adapter boundary (SPEC §5.4). Replay and live differ only in what implements this protocol."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

import polars as pl


class SourceUnavailable(Exception):
    """The source could not answer. This is recorded as a failed source, never as an empty result."""

    def __init__(self, reason: str, *, code: str = "source_unavailable") -> None:
        super().__init__(reason)
        self.code = code


@dataclass(frozen=True, slots=True)
class MetricData:
    frame: pl.DataFrame  # records.METRICS
    resolution_s: int  # nominal spacing of points; decides how many samples a full bucket has
    latency_stat: str  # the quantile this source exports, for example "p90"
    data_until: int | None  # newest point the source holds at or before the requested end


@dataclass(frozen=True, slots=True)
class SpanData:
    frame: pl.DataFrame  # records.SPANS
    data_until: int | None
    sampled: bool = False  # True when the source returned only some of the matching traces


@dataclass(frozen=True, slots=True)
class LogData:
    frame: pl.DataFrame  # records.LOGS
    data_until: int | None
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class ChangeData:
    frame: pl.DataFrame  # records.CHANGES
    coverage: Literal["recorded", "not_recorded"] = "recorded"


class TelemetryBackend(Protocol):
    """Read-only access to one environment. Times are epoch seconds; the end is exclusive."""

    async def metrics(
        self, services: Sequence[str], signals: Sequence[str], start: int, end: int
    ) -> MetricData: ...

    async def spans(self, services: Sequence[str], start: int, end: int) -> SpanData: ...

    async def logs(self, services: Sequence[str], start: int, end: int) -> LogData: ...

    async def changes(self, services: Sequence[str], start: int, end: int) -> ChangeData: ...
