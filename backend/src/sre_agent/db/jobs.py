"""The outbox as a work queue (SPEC §5.1): at-least-once delivery, one owner at a time.

The operations are the ones SQS offers, so the queue can be swapped: ``claim`` receives with a visibility
timeout, ``heartbeat`` extends it, ``retry_later`` returns the message with a delay, ``finish`` deletes it.
What SQS does not offer is the fence. Each claim raises it, and a worker that paused for too long finds its
own number out of date before it can write anything.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from sre_agent.db.pool import Conn, fetch_one

INVESTIGATE = "investigate"
ACTIVE = frozenset({"queued", "running", "waiting"})
Final = Literal["succeeded", "failed", "cancelled"]


class LeaseLost(Exception):
    """Another worker owns this job now, or it is over. Nothing more may be written for it."""


class Cancelled(Exception):
    """A person asked for this investigation to stop."""


@dataclass(frozen=True, slots=True)
class Job:
    tenant_id: UUID
    id: UUID
    incident_id: UUID
    ordinal: int
    attempts: int
    fence: int
    trace_id: str
    created_at: datetime
    started_at: datetime


async def enqueue(conn: Conn, tenant_id: UUID, incident_id: UUID, severity_rank: int, trace_id: str) -> int:
    """Queue the incident's next investigation and return its number. The caller holds the incident."""
    row = await fetch_one(
        conn,
        "INSERT INTO jobs_outbox "
        "(tenant_id, incident_id, job_type, ordinal, idempotency_key, severity_rank, trace_id) "
        "SELECT %(tenant)s, %(incident)s, %(type)s, n, concat_ws(':', %(incident)s, %(type)s, n), "
        "       %(rank)s, %(trace)s "
        "FROM (SELECT count(*)::int + 1 AS n FROM jobs_outbox "
        "      WHERE tenant_id = %(tenant)s AND incident_id = %(incident)s AND job_type = %(type)s) AS next "
        "RETURNING ordinal",
        {
            "tenant": tenant_id,
            "incident": incident_id,
            "type": INVESTIGATE,
            "rank": severity_rank,
            "trace": trace_id,
        },
    )
    assert row is not None
    ordinal: int = row["ordinal"]
    return ordinal


async def count_waiting(conn: Conn, tenant_id: UUID) -> int:
    row = await fetch_one(
        conn,
        "SELECT count(*) AS n FROM jobs_outbox WHERE tenant_id = %s AND state IN ('queued', 'waiting')",
        (tenant_id,),
    )
    assert row is not None
    n: int = row["n"]
    return n


async def raise_severity(conn: Conn, tenant_id: UUID, incident_id: UUID, severity_rank: int) -> None:
    await conn.execute(
        "UPDATE jobs_outbox SET severity_rank = %s WHERE tenant_id = %s AND incident_id = %s "
        "AND state IN ('queued', 'waiting', 'running') AND severity_rank > %s",
        (severity_rank, tenant_id, incident_id, severity_rank),
    )


async def request_cancel(conn: Conn, tenant_id: UUID, incident_id: UUID) -> str | None:
    """End a waiting job, or ask a running one to stop. Returns its state, or None if nothing is active."""
    row = await fetch_one(
        conn,
        "UPDATE jobs_outbox SET cancel_requested_at = coalesce(cancel_requested_at, now()), "
        "finished_at = CASE WHEN state = 'running' THEN NULL ELSE now() END, "
        "state = CASE WHEN state = 'running' THEN state ELSE 'cancelled' END "
        "WHERE tenant_id = %s AND incident_id = %s AND state IN ('queued', 'waiting', 'running') "
        "RETURNING state",
        (tenant_id, incident_id),
    )
    return None if row is None else row["state"]


# --- the worker's side -------------------------------------------------------


async def claim(conn: Conn, worker: str, lease_seconds: float, *, job_id: UUID | None = None) -> Job | None:
    """Take the most urgent ready job, or a specific ready job when job_id is supplied."""
    row = await fetch_one(
        conn,
        "UPDATE jobs_outbox AS job SET state = 'running', attempts = attempts + 1, fence = fence + 1, "
        "lease_owner = %s, lease_until = now() + make_interval(secs => %s), "
        "started_at = coalesce(started_at, now()) "
        "FROM (SELECT tenant_id, id FROM jobs_outbox "
        "      WHERE ((state IN ('queued', 'waiting') AND available_at <= now()) "
        "         OR (state = 'running' AND lease_until < now())) "
        "        AND (%s::uuid IS NULL OR id = %s) "
        "      ORDER BY severity_rank, created_at LIMIT 1 FOR NO KEY UPDATE SKIP LOCKED) AS next "
        "WHERE job.tenant_id = next.tenant_id AND job.id = next.id "
        "RETURNING job.tenant_id, job.id, job.incident_id, ordinal, attempts, fence, trace_id, created_at, "
        "started_at",
        (worker, lease_seconds, job_id, job_id),
    )
    return None if row is None else Job(**row)


async def heartbeat(conn: Conn, job: Job, lease_seconds: float) -> None:
    """Keep the job, or learn why not."""
    row = await fetch_one(
        conn,
        "UPDATE jobs_outbox SET lease_until = now() + make_interval(secs => %s) "
        "WHERE tenant_id = %s AND id = %s AND fence = %s AND state = 'running' "
        "RETURNING cancel_requested_at",
        (lease_seconds, job.tenant_id, job.id, job.fence),
    )
    _still_ours(row is not None, row is not None and row["cancel_requested_at"] is not None)


async def hold(conn: Conn, job: Job) -> None:
    """Keep the job locked until the transaction ends, or refuse. Every write a worker makes starts here."""
    row = await fetch_one(
        conn,
        "SELECT cancel_requested_at FROM jobs_outbox "
        "WHERE tenant_id = %s AND id = %s AND fence = %s AND state = 'running' FOR NO KEY UPDATE",
        (job.tenant_id, job.id, job.fence),
    )
    _still_ours(row is not None, row is not None and row["cancel_requested_at"] is not None)


async def finish(conn: Conn, job: Job, state: Final, error: str | None = None) -> None:
    done = await conn.execute(
        "UPDATE jobs_outbox SET state = %s, last_error = %s, finished_at = now(), "
        "lease_owner = NULL, lease_until = NULL "
        "WHERE tenant_id = %s AND id = %s AND fence = %s AND state = 'running'",
        (state, error, job.tenant_id, job.id, job.fence),
    )
    _still_ours(done.rowcount == 1, cancelled=False)


async def retry_later(conn: Conn, job: Job, delay_seconds: float, error: str) -> None:
    done = await conn.execute(
        "UPDATE jobs_outbox SET state = 'waiting', last_error = %s, "
        "available_at = now() + make_interval(secs => %s), lease_owner = NULL, lease_until = NULL "
        "WHERE tenant_id = %s AND id = %s AND fence = %s AND state = 'running'",
        (error, delay_seconds, job.tenant_id, job.id, job.fence),
    )
    _still_ours(done.rowcount == 1, cancelled=False)


async def release(conn: Conn, job: Job) -> None:
    """Hand the job back because this worker is stopping. The job is not to blame, so it costs no attempt."""
    done = await conn.execute(
        "UPDATE jobs_outbox SET state = 'waiting', attempts = attempts - 1, available_at = now(), "
        "lease_owner = NULL, lease_until = NULL "
        "WHERE tenant_id = %s AND id = %s AND fence = %s AND state = 'running'",
        (job.tenant_id, job.id, job.fence),
    )
    _still_ours(done.rowcount == 1, cancelled=False)


def _still_ours(held: bool, cancelled: bool) -> None:
    if not held:
        raise LeaseLost
    if cancelled:
        raise Cancelled
