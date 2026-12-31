"""Takes investigations off the queue and sees each one through to a recorded end (SPEC §5.1, SRE-07).

Any number of workers can run, and any of them may be killed at any point. Its lease then runs out, and
another worker takes the job and goes on from the last checkpoint. Only the holder of the current lease can
write, so nothing is written twice.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import time
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from mcp.server import Server

from sre_agent.agent.collect import ToolClient
from sre_agent.agent.graph import Graph, Investigation, build_graph, conclude, investigate
from sre_agent.db import jobs
from sre_agent.db.investigations import (
    StoredLedger,
    begin,
    forget,
    give_up,
    hand_back,
    postpone,
    read_brief,
    stop,
)
from sre_agent.db.jobs import Cancelled, Job, LeaseLost
from sre_agent.db.pool import CHECKPOINT_SCHEMA, Pool, open_pool
from sre_agent.db.tenants import Environment
from sre_agent.model.factory import open_model
from sre_agent.model.types import ModelClient
from sre_agent.samples import SampleStore, open_samples
from sre_agent.settings import Settings
from sre_agent.telemetry.adapters import open_backend
from sre_agent.tools.client import connect
from sre_agent.tools.results import ToolResult
from sre_agent.tools.server import build_server
from sre_agent.tools.service import ToolError, ToolService

log = logging.getLogger(__name__)

GRACE_S = 15.0  # for writing the report once the time budget is spent
MAX_DELAY_S = 60.0

OpenTools = Callable[[Environment], AbstractAsyncContextManager[ToolClient]]


@asynccontextmanager
async def open_server(environment: Environment) -> AsyncIterator[Server[Any]]:
    """The four tools, bound to one environment's telemetry and to the services it is known to have."""
    async with open_backend(environment.adapter, environment.config, environment.inventory) as backend:
        yield build_server(ToolService(environment.inventory, backend), environment.name)


@asynccontextmanager
async def open_tools(environment: Environment) -> AsyncIterator[ToolClient]:
    async with open_server(environment) as server, connect(server) as tools:
        yield tools


class _NoTools:
    """Stands in when an environment cannot be reached at all, so that the report can say so."""

    async def call(self, tool: str, args: Mapping[str, Any]) -> ToolResult:
        raise ToolError("tools_unavailable", "this environment's tools could not be opened", retryable=True)


class Worker:
    def __init__(
        self,
        settings: Settings,
        *,
        open_tools: OpenTools = open_tools,
        name: str | None = None,
        model: ModelClient | None = None,
    ) -> None:
        self.name = name or f"worker/{socket.gethostname()}/{os.getpid()}"
        self._settings = settings
        self._open_tools = open_tools
        self._model = model if model is not None else open_model(settings)
        self._stopping = asyncio.Event()

    def stop(self) -> None:
        """Take no more work and hand back what is running."""
        self._stopping.set()

    async def run(self) -> None:
        """Work until ``stop`` is called."""
        dsn, most = self._settings.database_url, self._settings.concurrency
        samples = open_samples(self._settings.samples)
        async with (
            open_pool(dsn, max_size=self._settings.db_connections) as pool,
            open_pool(dsn, max_size=most, schema=CHECKPOINT_SCHEMA) as checkpoints,
        ):
            graph = build_graph(AsyncPostgresSaver(checkpoints))
            desk = _Desk(self.name, self._settings, self._open_tools, pool, graph, samples, self._model)
            log.info("%s is ready for %d investigations at a time", self.name, most)
            await _until(self._stopping.wait(), self._take_jobs(desk, most))
            log.info("%s has stopped", self.name)

    async def _take_jobs(self, desk: _Desk, most: int) -> None:
        running: set[asyncio.Task[None]] = set()
        await desk.tidy_up()  # after workers that died before they could
        try:
            while True:
                job = await desk.next_job() if len(running) < most else None
                if job is not None:
                    running.add(asyncio.create_task(desk.handle(job)))
                elif running:
                    idle = None if len(running) == most else self._settings.poll_seconds
                    done, _ = await asyncio.wait(running, timeout=idle, return_when=asyncio.FIRST_COMPLETED)
                    running -= done
                else:
                    await asyncio.sleep(self._settings.poll_seconds)
        finally:
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)


class _Desk:
    """How one job is handled."""

    def __init__(
        self,
        name: str,
        settings: Settings,
        open_tools: OpenTools,
        pool: Pool,
        graph: Graph,
        samples: SampleStore | None,
        model: ModelClient | None,
    ) -> None:
        self._name = name
        self._settings = settings
        self._open_tools = open_tools
        self._pool = pool
        self._graph = graph
        self._samples = samples
        self._model = model

    async def next_job(self) -> Job | None:
        try:
            return await begin(self._pool, self._name, self._settings.lease_seconds)
        except psycopg.Error:
            log.exception("could not look for work; will try again")
            return None

    async def handle(self, job: Job) -> None:
        """One attempt, from claim to a recorded end."""
        log.info("investigating %s, attempt %d (trace %s)", job.incident_id, job.attempts, job.trace_id)
        try:
            await _until(self._keep(job), self._attempt(job))
        except LeaseLost:
            log.warning("%s went to another worker", job.incident_id)
        except Cancelled:
            await self._record(job, stop(self._pool, job, self._name))
        except asyncio.CancelledError:  # the worker is shutting down
            await self._record(job, hand_back(self._pool, job, self._name))
            raise
        except Exception as e:
            log.exception("attempt %d of %s failed", job.attempts, job.incident_id)
            await self._record(job, self._after_failure(job, type(e).__name__))
        else:
            log.info("finished %s", job.incident_id)
        await self.tidy_up(job)

    async def _attempt(self, job: Job) -> None:
        await run_attempt(
            self._pool,
            job,
            self._name,
            self._settings,
            self._graph,
            self._samples,
            self._model,
            self._open_tools,
        )

    async def _after_failure(self, job: Job, error: str) -> None:
        if job.attempts > self._settings.max_attempts:
            await give_up(self._pool, job, self._name, error=error)
            return
        delay = min(MAX_DELAY_S, 2.0**job.attempts)
        await postpone(self._pool, job, self._name, delay_seconds=delay, error=error)

    async def _keep(self, job: Job) -> None:
        """Renew the lease until it is lost or the job is cancelled."""
        while True:
            await asyncio.sleep(self._settings.lease_seconds / 3)
            try:
                async with self._pool.connection() as conn:
                    await jobs.heartbeat(conn, job, self._settings.lease_seconds)
            except psycopg.Error:
                log.warning("could not renew the lease of %s", job.incident_id, exc_info=True)

    async def _record(self, job: Job, ending: Coroutine[Any, Any, None]) -> None:
        """Write down how the attempt ended. If that fails too, the lease runs out and the job comes back."""
        try:
            await ending
        except LeaseLost:
            log.warning("%s went to another worker", job.incident_id)
        except Cancelled:
            await self._record(job, stop(self._pool, job, self._name))
        except psycopg.Error:
            log.exception("could not record how the attempt at %s ended", job.incident_id)

    async def tidy_up(self, job: Job | None = None) -> None:
        try:
            await forget(self._pool, job)
        except psycopg.Error:
            log.warning("could not delete old checkpoints; the next worker to start will", exc_info=True)
        if self._samples is None:
            return
        too_old = datetime.now(UTC) - timedelta(days=self._settings.sample_days)
        try:
            await self._samples.clean(before=too_old)
        except Exception:
            log.warning("could not delete old samples; will try again", exc_info=True)


@asynccontextmanager
async def _tools_or_no_tools(opener: OpenTools, environment: Environment) -> AsyncIterator[ToolClient]:
    async with AsyncExitStack() as stack:
        tools: ToolClient = _NoTools()
        try:
            tools = await stack.enter_async_context(opener(environment))
        except Exception:
            log.exception("the tools of %s could not be opened", environment.name)
        yield tools


async def run_attempt(
    pool: Pool,
    job: Job,
    worker: str,
    settings: Settings,
    graph: Graph,
    samples: SampleStore | None,
    model: ModelClient | None,
    open_tools: OpenTools,
) -> None:
    """Run one attempt through the shared investigation path."""
    limit = settings.max_attempts
    if job.attempts > limit + 1:  # the last one died as well
        await give_up(pool, job, worker, error="repeated_failures")
        return
    budget = settings.wall_budget_seconds
    brief = await read_brief(pool, job)
    work = Investigation(
        alert=brief.alert,
        inventory=brief.environment.inventory,
        tools=_NoTools(),
        ledger=StoredLedger(pool, job, worker, samples),
        started=job.started_at.timestamp(),
        deadline=time.monotonic() + budget,
        tool_timeout_s=settings.tool_timeout_seconds,
        model=model,
    )
    if job.attempts > limit:
        await conclude(work, cut_short="repeated_failures")
        return
    try:
        async with (
            asyncio.timeout(budget + GRACE_S) as clock,
            _tools_or_no_tools(open_tools, brief.environment) as tools,
        ):
            await investigate(graph, replace(work, tools=tools), thread=str(job.id))
    except TimeoutError:
        if not clock.expired():
            raise
        log.warning("%s ran out of time; writing up what is stored", job.incident_id)
        await conclude(work, cut_short="time_budget")


async def _until(end: Coroutine[Any, Any, object], work: Coroutine[Any, Any, None]) -> None:
    """Run ``work`` until it is done or ``end`` is, and raise what the first of them raises."""
    working, ending = asyncio.create_task(work), asyncio.create_task(end)
    try:
        await asyncio.wait({working, ending}, return_when=asyncio.FIRST_COMPLETED)
        await (working if working.done() else ending)
    finally:
        working.cancel()
        ending.cancel()
        await asyncio.gather(working, ending, return_exceptions=True)


async def serve(settings: Settings) -> None:
    """Run one worker until the process is asked to stop."""
    worker = Worker(settings)
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, worker.stop)
    await worker.run()
