"""Live telemetry of the OpenTelemetry Demo, in docker compose or in Kubernetes (docs/DECISIONS.md §10.4).

Read-only, and blind to what switches the demo's faults on. Each source is asked by itself, so one that is
down leaves the other three.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass

import httpx
from pydantic import BaseModel, ConfigDict

from sre_agent.domain.inventory import Inventory
from sre_agent.telemetry.backend import ChangeData, LogData, MetricData, SpanData, TelemetryBackend
from sre_agent.telemetry.live.jaeger import Jaeger
from sre_agent.telemetry.live.kubernetes import Kubernetes, KubernetesSettings
from sre_agent.telemetry.live.names import Names
from sre_agent.telemetry.live.opensearch import OpenSearch, OpenSearchSettings
from sre_agent.telemetry.live.prometheus import Prometheus
from sre_agent.telemetry.live.source import Source, SourceSettings
from sre_agent.telemetry.records import CHANGES


class OtelDemoSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    prometheus: SourceSettings
    jaeger: SourceSettings
    opensearch: OpenSearchSettings
    kubernetes: KubernetesSettings | None = None  # None: docker compose, which keeps no record of changes


@dataclass(frozen=True, slots=True)
class _OtelDemo:
    prometheus: Prometheus
    jaeger: Jaeger
    opensearch: OpenSearch
    kubernetes: Kubernetes | None

    async def metrics(
        self, services: Sequence[str], signals: Sequence[str], start: int, end: int
    ) -> MetricData:
        return await self.prometheus.metrics(services, signals, start, end)

    async def spans(self, services: Sequence[str], start: int, end: int) -> SpanData:
        return await self.jaeger.spans(services, start, end)

    async def logs(self, services: Sequence[str], start: int, end: int) -> LogData:
        return await self.opensearch.logs(services, start, end)

    async def changes(self, services: Sequence[str], start: int, end: int) -> ChangeData:
        if self.kubernetes is None:
            return ChangeData(frame=CHANGES.to_frame(), coverage="not_recorded")
        return await self.kubernetes.changes(services, start, end)


@asynccontextmanager
async def open_otel_demo(
    settings: OtelDemoSettings,
    inventory: Inventory,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], float] = time.time,
) -> AsyncIterator[TelemetryBackend]:
    names = Names(inventory)
    cluster = settings.kubernetes
    namespace = cluster.namespace if cluster else None
    async with AsyncExitStack() as stack:

        async def connect(name: str, to: SourceSettings) -> Source:
            return await stack.enter_async_context(Source(name, to, transport))

        yield _OtelDemo(
            Prometheus(await connect("Prometheus", settings.prometheus), names, clock, namespace),
            Jaeger(await connect("Jaeger", settings.jaeger), names, clock),
            OpenSearch(
                await connect("OpenSearch", settings.opensearch), names, clock, settings.opensearch.index
            ),
            Kubernetes(await connect("Kubernetes", cluster.api), names, cluster.namespace)
            if cluster and cluster.api
            else None,
        )
