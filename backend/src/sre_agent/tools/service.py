"""The four read-only tools of one environment (SPEC §5.1). What a tool may touch and show is decided here."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any

import polars as pl
from pydantic import ValidationError

from sre_agent.domain.inventory import Inventory
from sre_agent.telemetry.backend import ChangeData, LogData, SourceUnavailable, SpanData, TelemetryBackend
from sre_agent.tools.arguments import (
    ListChangesArguments,
    MetricWindowArguments,
    SearchLogsArguments,
    ToolArguments,
    TraceSampleArguments,
)
from sre_agent.tools.redact import redact_columns
from sre_agent.tools.results import ChangeList, LogSearch, MetricWindow, ToolResult, TraceSample
from sre_agent.tools.summarise import summarise_changes, summarise_logs, summarise_metrics, summarise_spans


class ToolError(Exception):
    """A call that produced no evidence. ``code`` is stable and safe to show."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    arguments: type[ToolArguments]
    result: type[ToolResult]


TOOLS: Mapping[str, ToolSpec] = MappingProxyType(
    {
        spec.name: spec
        for spec in (
            ToolSpec(
                "metric_window",
                "Per-minute error rate, latency, saturation and traffic for services, with sample counts.",
                MetricWindowArguments,
                MetricWindow,
            ),
            ToolSpec(
                "trace_sample",
                "Errors and delay per call edge, failures inside services, calls to other hosts, examples.",
                TraceSampleArguments,
                TraceSample,
            ),
            ToolSpec(
                "search_logs",
                "Per-minute error lines and the most common messages, optionally matching literal words.",
                SearchLogsArguments,
                LogSearch,
            ),
            ToolSpec(
                "list_changes",
                "Deploys, config changes and scaling events recorded for services.",
                ListChangesArguments,
                ChangeList,
            ),
        )
    }
)


class ToolService:
    """Bound to one environment when it is built, so no argument can reach another one.

    Texts are redacted as they arrive. A later length limit could cut a secret so that no rule knows it, and
    a search over the raw text would let a caller guess what was hidden.
    """

    def __init__(self, inventory: Inventory, backend: TelemetryBackend) -> None:
        self._inventory = inventory
        self._backend = backend
        self._run: Mapping[str, Callable[[Any, list[str]], Awaitable[ToolResult]]] = {
            "metric_window": self._metric_window,
            "trace_sample": self._trace_sample,
            "search_logs": self._search_logs,
            "list_changes": self._list_changes,
        }

    @property
    def services(self) -> tuple[str, ...]:
        return self._inventory.names

    async def call(self, tool: str, args: Mapping[str, Any]) -> ToolResult:
        spec = TOOLS.get(tool)
        if spec is None:
            raise ToolError("unknown_tool", f"there is no tool named {tool!r}")
        try:
            parsed = spec.arguments.model_validate(dict(args))
        except ValidationError as e:
            raise ToolError("invalid_arguments", _explain(e)) from None
        services = self._approved(parsed.services)
        try:
            return await self._run[tool](parsed, services)
        except SourceUnavailable as e:
            raise ToolError(e.code, str(e), retryable=True) from e

    def _approved(self, names: tuple[str, ...]) -> list[str]:
        found: list[str] = []
        for name in names:
            service = self._inventory.resolve(name)
            if service is None:
                raise ToolError("service_not_in_inventory", f"{name!r} is not a service of this environment")
            if service not in found:
                found.append(service)
        return found

    async def _metric_window(self, a: MetricWindowArguments, services: list[str]) -> MetricWindow:
        signals = list(dict.fromkeys(a.signals))
        data = await self._backend.metrics(services, signals, a.start, a.end)
        return await asyncio.to_thread(
            summarise_metrics,
            data,
            services=services,
            signals=signals,
            start=a.start,
            end=a.end,
            step=a.step_seconds,
        )

    async def _trace_sample(self, a: TraceSampleArguments, services: list[str]) -> TraceSample:
        data = await self._backend.spans(services, a.start, a.end)
        ours = await asyncio.to_thread(_bound, data, self._inventory)
        return await asyncio.to_thread(
            summarise_spans,
            await asyncio.to_thread(_redacted, ours, "operation", "status_message", "route", "peer_address"),
            services=services,
            known_addresses=self._inventory.addresses,
            start=a.start,
            end=a.end,
            step=a.step_seconds,
        )

    async def _search_logs(self, a: SearchLogsArguments, services: list[str]) -> LogSearch:
        data = await self._backend.logs(services, a.start, a.end)
        return await asyncio.to_thread(
            summarise_logs,
            await asyncio.to_thread(_redacted, data, "message"),
            services=services,
            query=a.query,
            start=a.start,
            end=a.end,
            step=a.step_seconds,
        )

    async def _list_changes(self, a: ListChangesArguments, services: list[str]) -> ChangeList:
        data = _redacted(await self._backend.changes(services, a.start, a.end), "summary")
        return summarise_changes(data, services=services, start=a.start, end=a.end, step=a.step_seconds)


def _bound(data: SpanData, inventory: Inventory) -> SpanData:
    """Only what services of the inventory recorded. A call to anybody else goes to an address, not a service.

    Whatever this leaves as a service can end up as the suspect, and as an argument of the next check.
    """
    ours = pl.col("peer_service").is_in(inventory.names)
    address = pl.when(ours).then("peer_address").otherwise(pl.coalesce("peer_address", "peer_service"))
    frame = data.frame.filter(pl.col("service").is_in(inventory.names)).with_columns(
        pl.when(ours).then("peer_service").alias("peer_service"), address.alias("peer_address")
    )
    return replace(data, frame=frame)


def _redacted[D: (SpanData, LogData, ChangeData)](data: D, *columns: str) -> D:
    return replace(data, frame=redact_columns(data.frame, columns))


def _explain(error: ValidationError) -> str:
    """Say which argument is wrong and why, without echoing what was sent."""
    return "; ".join(
        f"{'.'.join(str(part) for part in e['loc']) or 'window'}: {e['msg']}" for e in error.errors()[:5]
    )
