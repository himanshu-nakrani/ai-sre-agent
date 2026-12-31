"""Everything a worker writes, one transaction per function.

Each one checks that the job is still this worker's, so one that lost its lease changes nothing. The incident,
the job and the audit trail always change together.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sre_agent.db import events, incidents, jobs, reports
from sre_agent.db import model_calls as model_call_store
from sre_agent.db.evidence import load_evidence, save_step, stored_steps
from sre_agent.db.jobs import Job
from sre_agent.db.pool import Conn, Pool, fetch_all, fetch_one
from sre_agent.db.tenants import Environment, load_environment
from sre_agent.domain.alert import Alert
from sre_agent.domain.model_call import ModelCallRecord
from sre_agent.domain.report import Report
from sre_agent.domain.steps import Evidence, Outcome, Step
from sre_agent.samples import SampleStore

log = logging.getLogger(__name__)

SAMPLE_TIMEOUT_S = 10.0


@dataclass(frozen=True, slots=True)
class Brief:
    """What a worker is told before it starts."""

    alert: Alert
    environment: Environment


async def begin(pool: Pool, worker: str, lease_seconds: float, *, job_id: UUID | None = None) -> Job | None:
    """Take the next job, or a specific job, if there is one."""
    async with pool.connection() as conn, conn.transaction():
        job = await jobs.claim(conn, worker, lease_seconds, job_id=job_id)
        if job is None:
            return None
        await incidents.set_state(conn, job.tenant_id, job.incident_id, "running")
        kind = "investigation.started" if job.fence == 1 else "investigation.resumed"
        await _record(conn, job, worker, kind, investigation=job.ordinal, attempt=job.attempts)
        return job


async def read_brief(pool: Pool, job: Job) -> Brief:
    async with pool.connection() as conn:
        row = await fetch_one(
            conn,
            "SELECT environment, fingerprint, service_hint, affected_route, severity, onset_at, "
            "window_seconds FROM incidents WHERE tenant_id = %s AND id = %s",
            (job.tenant_id, job.incident_id),
        )
        assert row is not None
        environment = await load_environment(conn, job.tenant_id, row["environment"])
    assert environment is not None  # a foreign key says so
    return Brief(
        alert=Alert(
            fingerprint=row["fingerprint"],
            service=row["service_hint"],
            onset=int(row["onset_at"].timestamp()),
            severity=row["severity"],
            affected_route=row["affected_route"],
            window_seconds=row["window_seconds"],
        ),
        environment=environment,
    )


@dataclass(frozen=True, slots=True)
class StoredLedger:
    """An investigation's record in the database, as the graph uses it."""

    pool: Pool
    job: Job
    worker: str
    samples: SampleStore | None = None

    async def plan(self, steps: Sequence[Step], round: int) -> None:
        async with self.pool.connection() as conn, conn.transaction():
            await jobs.hold(conn, self.job)
            await self._record(conn, "investigation.planned", round=round, tools=[s.tool for s in steps])

    async def stored_steps(self) -> set[int]:
        async with self.pool.connection() as conn:
            return await stored_steps(conn, self.job)

    async def save(self, step: int, round: int, outcome: Outcome) -> None:
        outcome = await self._keep_sample(step, outcome)
        async with self.pool.connection() as conn, conn.transaction():
            await jobs.hold(conn, self.job)
            new = await save_step(conn, self.job, step, round, outcome, actor=self.worker)
            if new is not None:
                await self._record(
                    conn,
                    "evidence.saved",
                    tool=outcome.step.tool,
                    round=round,
                    status=outcome.status,
                    error_code=outcome.error_code,
                    observations=new,
                )

    async def _keep_sample(self, step: int, outcome: Outcome) -> Outcome:
        """Before the observations are stored, so that none of them points at something that is not there."""
        if self.samples is None or outcome.sample is None:
            return outcome
        job = self.job
        # The fence makes the key this attempt's own, so a worker that lost its lease overwrites nothing.
        key = f"{job.tenant_id}/{job.incident_id}/{job.id}/{step}-{job.fence}.json"
        try:
            async with asyncio.timeout(SAMPLE_TIMEOUT_S):
                await self.samples.put(key, outcome.sample.encode())
        except Exception:
            log.warning("could not keep a sample of %s", job.incident_id, exc_info=True)
            return outcome
        pointing = [o.model_copy(update={"payload_ref": key}) for o in outcome.observations]
        return outcome.model_copy(update={"observations": pointing})

    async def evidence(self) -> Evidence:
        async with self.pool.connection() as conn:
            return await load_evidence(conn, self.job)

    async def record_model_call(self, entry: ModelCallRecord) -> None:
        async with self.pool.connection() as conn, conn.transaction():
            await jobs.hold(conn, self.job)
            if not await model_call_store.record(conn, self.job, entry):
                return
            await self._record(
                conn,
                "model.called",
                operation=entry.operation,
                status=entry.status,
                model_id=entry.model_id,
                model_revision=entry.model_revision,
                prompt_revision=entry.prompt_revision,
                input_tokens=entry.input_tokens,
                output_tokens=entry.output_tokens,
                cost_usd=str(entry.cost_usd),
                error_code=entry.error_code,
            )

    async def model_calls(self) -> tuple[ModelCallRecord, ...]:
        async with self.pool.connection() as conn:
            return await model_call_store.load(conn, self.job)

    async def conclude(self, report: Report, first_abnormal: int | None) -> None:
        """The report, the incident's outcome and the end of the job, together or not at all."""
        async with self.pool.connection() as conn, conn.transaction():
            await jobs.hold(conn, self.job)
            assert await incidents.lock_incident(conn, self.job.tenant_id, self.job.incident_id)
            revision = await reports.save_report(conn, self.job, report)
            await jobs.finish(conn, self.job, "succeeded")
            await conn.execute(
                "UPDATE incidents SET first_abnormal_at = coalesce(%s, first_abnormal_at) "
                "WHERE tenant_id = %s AND id = %s",
                (
                    None if first_abnormal is None else datetime.fromtimestamp(first_abnormal, UTC),
                    self.job.tenant_id,
                    self.job.incident_id,
                ),
            )
            await incidents.set_state(conn, self.job.tenant_id, self.job.incident_id, "succeeded")
            await self._record(
                conn, "report.saved", revision=revision, state=report.state, cut_short=report.cut_short
            )
            await self._record(conn, "investigation.succeeded", revision=revision)

    async def _record(self, conn: Conn, type: str, **payload: object) -> None:
        await _record(conn, self.job, self.worker, type, **payload)


async def postpone(pool: Pool, job: Job, worker: str, *, delay_seconds: float, error: str) -> None:
    async with pool.connection() as conn, conn.transaction():
        await jobs.hold(conn, job)  # a cancelled job is not worth another try
        await jobs.retry_later(conn, job, delay_seconds, error)
        await _wait(conn, job, worker, reason=error, retry_in_seconds=round(delay_seconds))


async def hand_back(pool: Pool, job: Job, worker: str) -> None:
    """For a worker that is shutting down. Another one goes on from the last checkpoint."""
    async with pool.connection() as conn, conn.transaction():
        await jobs.hold(conn, job)
        await jobs.release(conn, job)
        await _wait(conn, job, worker, reason="worker_stopping", retry_in_seconds=0)


async def stop(pool: Pool, job: Job, worker: str) -> None:
    """Somebody cancelled it."""
    await _end(pool, job, worker, "cancelled")


async def give_up(pool: Pool, job: Job, worker: str, *, error: str) -> None:
    """Not even a partial report could be written (SPEC §9)."""
    await _end(pool, job, worker, "failed", error)


async def forget(pool: Pool, job: Job | None = None) -> None:
    """Delete the checkpoints of this investigation if it is over, or of all that are.

    The evidence, the report and the events tell its story from then on.
    """
    async with pool.connection() as conn, conn.transaction():
        over = await fetch_all(
            conn,
            "SELECT DISTINCT c.thread_id FROM checkpoints.checkpoints c "
            "JOIN jobs_outbox j ON j.id::text = c.thread_id WHERE j.finished_at IS NOT NULL "
            "AND (%(id)s::uuid IS NULL OR (j.tenant_id = %(tenant)s AND j.id = %(id)s))",
            {"id": job and job.id, "tenant": job and job.tenant_id},
        )
        threads = [row["thread_id"] for row in over]
        await conn.execute("DELETE FROM checkpoints.checkpoint_writes WHERE thread_id = ANY(%s)", (threads,))
        await conn.execute("DELETE FROM checkpoints.checkpoint_blobs WHERE thread_id = ANY(%s)", (threads,))
        await conn.execute("DELETE FROM checkpoints.checkpoints WHERE thread_id = ANY(%s)", (threads,))


async def _end(pool: Pool, job: Job, worker: str, state: jobs.Final, error: str | None = None) -> None:
    async with pool.connection() as conn, conn.transaction():
        await jobs.finish(conn, job, state, error)
        await incidents.set_state(conn, job.tenant_id, job.incident_id, state)
        await _record(conn, job, worker, f"investigation.{state}", **({"reason": error} if error else {}))


async def _wait(conn: Conn, job: Job, worker: str, **payload: object) -> None:
    await incidents.set_state(conn, job.tenant_id, job.incident_id, "waiting")
    await _record(conn, job, worker, "investigation.postponed", attempt=job.attempts, **payload)


async def _record(conn: Conn, job: Job, worker: str, type: str, **payload: object) -> None:
    await events.append(
        conn,
        tenant_id=job.tenant_id,
        incident_id=job.incident_id,
        type=type,
        actor=worker,
        trace_id=job.trace_id,
        payload=payload,
    )
