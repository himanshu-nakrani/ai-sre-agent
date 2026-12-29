"""Recorded telemetry behind the live protocol (SPEC §5.4). It knows files and times, never the answer."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import polars as pl
from pydantic import BaseModel, ConfigDict

from sre_agent.domain.alert import Alert
from sre_agent.domain.inventory import Inventory, Service
from sre_agent.telemetry.backend import ChangeData, LogData, MetricData, SourceUnavailable, SpanData
from sre_agent.telemetry.records import CHANGES, LOGS, METRICS, SPANS, conform

US = 1_000_000


class RecordedTelemetry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    metric_resolution_s: int
    latency_stat: str
    change_coverage: Literal["recorded", "not_recorded"]


class _CaseFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    environment: str
    alert: Alert
    services: tuple[Service, ...]
    telemetry: RecordedTelemetry


@dataclass(frozen=True, slots=True)
class ReplayBackend:
    """Read-only access to one recorded environment. A missing file is a source that is down."""

    folder: Path
    about: RecordedTelemetry

    async def metrics(
        self, services: Sequence[str], signals: Sequence[str], start: int, end: int
    ) -> MetricData:
        def read() -> MetricData:
            rows = self._scan("metrics")
            wanted = (
                pl.col("ts").is_between(start, end, closed="left")
                & pl.col("service").is_in(list(services))
                & pl.col("signal").is_in(list(signals))
            )
            return MetricData(
                frame=conform(rows.filter(wanted).collect(), METRICS),
                resolution_s=self.about.metric_resolution_s,
                latency_stat=self.about.latency_stat,
                data_until=_newest(rows, "ts", end),
            )

        return await asyncio.to_thread(read)

    async def spans(self, services: Sequence[str], start: int, end: int) -> SpanData:
        def read() -> SpanData:
            rows = self._scan("spans")
            window = rows.filter(pl.col("start_us").is_between(start * US, end * US, closed="left"))
            through = window.filter(pl.col("service").is_in(list(services))).select("trace_id").unique()
            until = _newest(rows, "start_us", end * US)
            return SpanData(
                frame=conform(window.join(through, on="trace_id", how="semi").collect(), SPANS),
                data_until=None if until is None else until // US,
            )

        return await asyncio.to_thread(read)

    async def logs(self, services: Sequence[str], start: int, end: int) -> LogData:
        def read() -> LogData:
            rows = self._scan("logs")
            wanted = pl.col("ts_us").is_between(start * US, end * US, closed="left") & pl.col(
                "service"
            ).is_in(list(services))
            until = _newest(rows, "ts_us", end * US)
            return LogData(
                frame=conform(rows.filter(wanted).collect(), LOGS),
                data_until=None if until is None else until // US,
            )

        return await asyncio.to_thread(read)

    async def changes(self, services: Sequence[str], start: int, end: int) -> ChangeData:
        def read() -> ChangeData:
            if self.about.change_coverage == "not_recorded":
                return ChangeData(frame=CHANGES.to_frame(), coverage="not_recorded")
            wanted = pl.col("at").is_between(start, end, closed="left") & pl.col("service").is_in(
                list(services)
            )
            return ChangeData(frame=conform(self._scan("changes").filter(wanted).collect(), CHANGES))

        return await asyncio.to_thread(read)

    def _scan(self, name: str) -> pl.LazyFrame:
        path = self.folder / f"{name}.parquet"
        if not path.exists():
            raise SourceUnavailable(f"the {name} source did not answer")
        return pl.scan_parquet(path)


def _newest(rows: pl.LazyFrame, column: str, before: int) -> int | None:
    newest = rows.filter(pl.col(column) < before).select(pl.col(column).max()).collect().item()
    return None if newest is None else int(newest)


@dataclass(frozen=True, slots=True)
class ReplayCase:
    environment: str
    alert: Alert
    inventory: Inventory
    backend: ReplayBackend


def load_case(folder: Path) -> ReplayCase:
    case = _CaseFile.model_validate(json.loads((folder / "case.json").read_text()))
    return ReplayCase(
        environment=case.environment,
        alert=case.alert,
        inventory=Inventory(services=case.services),
        backend=ReplayBackend(folder, case.telemetry),
    )
