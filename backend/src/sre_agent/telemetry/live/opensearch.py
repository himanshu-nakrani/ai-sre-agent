"""Log lines from OpenSearch, as the collector of the demo shop stores them (docs/DECISIONS.md §10.4).

They are looked up by when they arrived. The time a line was written is missing for some services, which
OpenSearch then shows as 1970.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import polars as pl
from pydantic import Field

from sre_agent.telemetry.backend import LogData
from sre_agent.telemetry.live.names import MENTIONS_SWITCH, Names
from sre_agent.telemetry.live.source import READ_TIMEOUT_S, SETTLE_S, Answer, Source, SourceSettings, each
from sre_agent.telemetry.records import LOGS

STEP = 60
MAX_LINES = 2_000  # per minute; the least severe are left out

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_A_YEAR = timedelta(days=365)
_LEVELS = ("trace", "debug", "info", "warn", "error", "fatal")  # four severity numbers each, from 1
_ERROR_FIELDS = ("exception.message", "error", "err")
_FIELDS = ["@timestamp", "observedTimestamp", "body", "severity", "resource", "attributes", "traceId"]
_switch = re.compile(MENTIONS_SWITCH)


class OpenSearchSettings(SourceSettings):
    index: str = Field(default="otel-logs-*", pattern=r"^[a-z0-9][a-z0-9_.\-]*\*?$")


class _Severity(Answer):
    number: int = 0
    text: str | None = None


class _Line(Answer):
    written: datetime = Field(alias="@timestamp")
    arrived: datetime = Field(alias="observedTimestamp")
    body: str = ""
    severity: _Severity = _Severity()
    resource: dict[str, Any]
    attributes: dict[str, Any] = Field(default_factory=dict)
    trace_id: str | None = Field(default=None, alias="traceId")


class _Hit(Answer):
    line: _Line = Field(alias="_source")


class _Total(Answer):
    value: int


class _Hits(Answer):
    total: _Total
    hits: list[_Hit]


class _Shards(Answer):
    total: int
    successful: int


class _Found(Answer):
    timed_out: bool
    shards: _Shards = Field(alias="_shards")
    hits: _Hits


class OpenSearch:
    def __init__(
        self, source: Source, names: Names, clock: Callable[[], float], index: str = "otel-logs-*"
    ) -> None:
        self._source = source
        self._names = names
        self._clock = clock
        self._path = f"/{index}/_search"

    async def logs(self, services: Sequence[str], start: int, end: int) -> LogData:
        until = min(end, int(self._clock()) - SETTLE_S)
        if until <= start:
            return LogData(frame=LOGS.to_frame(), data_until=None)
        arrived = until + SETTLE_S  # a line is stored a moment after it was written
        newest, *minutes = await each(
            [
                self._newest(until),
                *(self._lines(services, at, min(at + STEP, arrived)) for at in range(start, arrived, STEP)),
            ]
        )
        lines = [hit.line for minute in minutes for hit in minute.hits.hits]
        return LogData(
            frame=await asyncio.to_thread(self._frame, lines, services, until),
            data_until=next((_us(hit.line.arrived) // 1_000_000 for hit in newest.hits.hits), None),
            truncated=any(minute.hits.total.value > len(minute.hits.hits) for minute in minutes),
        )

    async def _lines(self, services: Sequence[str], start: int, end: int) -> _Found:
        named = {"terms": {"resource.service.name.keyword": self._names.spellings(services)}}
        severest = {"severity.number": {"order": "desc", "missing": "_last", "unmapped_type": "long"}}
        return await self._search([_arrived(gte=start, lt=end), named], [severest], MAX_LINES)

    async def _newest(self, until: int) -> _Found:
        """How far the source got. Any service will do: one that says nothing does not make it stale."""
        latest = {"observedTimestamp": {"order": "desc", "unmapped_type": "date"}}
        return await self._search([_arrived(lt=until)], [latest], 1)

    async def _search(self, filters: list[Any], sort: list[Any], size: int) -> _Found:
        found = await self._source.ask(
            _Found,
            "POST",
            self._path,
            json={
                "size": size,
                "track_total_hits": True,
                "timeout": f"{READ_TIMEOUT_S:g}s",
                "_source": _FIELDS,
                "query": {"bool": {"filter": filters}},
                "sort": sort,
            },
        )
        if found.shards.total == 0:
            raise self._source.failed("has no index of that name")
        if found.timed_out or found.shards.successful < found.shards.total:
            raise self._source.failed("could not search everything")
        return found

    def _frame(self, lines: Iterable[_Line], services: Sequence[str], until: int) -> pl.DataFrame:
        rows = []
        for line in lines:
            service = self._names.resolve(line.resource.get("service.name"))
            at = _us(line.written if line.written - _EPOCH > _A_YEAR else line.arrived)
            message = _message(line)
            if service in services and at < until * 1_000_000 and not _switch.search(message):
                rows.append((at, service, _level(line.severity), message, line.trace_id))
        return pl.DataFrame(rows, schema=LOGS, orient="row")


def _arrived(**limits: int) -> dict[str, Any]:
    return {
        "range": {
            "observedTimestamp": {
                key: datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                for key, at in limits.items()
            }
        }
    }


def _us(at: datetime) -> int:
    return (at - _EPOCH) // timedelta(microseconds=1)


def _level(severity: _Severity) -> str | None:
    """The number means the same in every language, the text does not. Some services send neither."""
    if 1 <= severity.number <= 4 * len(_LEVELS):
        return _LEVELS[(severity.number - 1) // 4]
    return severity.text or None


def _message(line: _Line) -> str:
    """The text and the error behind it. "failed to charge card" alone does not say whose failure it was."""
    text = line.body.strip()
    for field in _ERROR_FIELDS:
        error = line.attributes.get(field)
        if isinstance(error, dict):
            error = error.get("message")
        if isinstance(error, str) and error.strip() and error.strip() not in text:
            return f"{text}: {error.strip()}"
    return text
