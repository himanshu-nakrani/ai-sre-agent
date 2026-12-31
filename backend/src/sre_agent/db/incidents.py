"""From alerts to incidents (SRE-01), and what a commander may do to an investigation.

Every function runs in the caller's transaction. Rows are locked in one order everywhere, job before incident.
Alert intake takes its fingerprint and then tenant-capacity advisory locks; report creation takes the job row
lock before the incident row lock shared with reviews.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sre_agent.db import events, jobs
from sre_agent.db.pool import Conn, fetch_one
from sre_agent.domain.alert import SEVERITIES, Alert

CORRELATION_WINDOW = timedelta(minutes=5)


class QueueFull(Exception):
    """Too many investigations are waiting to accept another."""


class InvestigationActive(Exception):
    """The incident is already being investigated."""


@dataclass(frozen=True, slots=True)
class Origin:
    """Who asked, for the audit trail."""

    tenant_id: UUID
    actor: str
    trace_id: str


@dataclass(frozen=True, slots=True)
class Accepted:
    incident_id: UUID
    state: str
    correlated: bool
    alert_count: int


async def lock_fingerprint(conn: Conn, tenant_id: UUID, environment: str, fingerprint: str) -> None:
    """Alerts for one fingerprint are handled one at a time, so two at once cannot both open an incident."""
    key = f"{tenant_id}\x1f{environment}\x1f{fingerprint}"
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))


async def lock_capacity(conn: Conn, tenant_id: UUID) -> None:
    """Serialize new-incident capacity checks per tenant, after the fingerprint lock and never for joins."""
    key = f"queue-capacity\x1f{tenant_id}"
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))


async def lock_incident(conn: Conn, tenant_id: UUID, incident_id: UUID) -> bool:
    """Take the report/review lock, after any job row lock; False when this tenant has no such incident."""
    row = await fetch_one(
        conn,
        "SELECT 1 FROM incidents WHERE tenant_id = %s AND id = %s FOR NO KEY UPDATE",
        (tenant_id, incident_id),
    )
    return row is not None


async def accept_alert(
    conn: Conn, origin: Origin, environment: str, alert: Alert, *, received_at: datetime, max_waiting: int
) -> Accepted:
    """Join the open correlation window or start an incident. The API caller holds the fingerprint lock."""
    known = await fetch_one(
        conn,
        "SELECT id FROM incidents WHERE tenant_id = %s AND environment = %s AND fingerprint = %s "
        "AND first_seen_at > %s ORDER BY first_seen_at DESC LIMIT 1",
        (origin.tenant_id, environment, alert.fingerprint, received_at - CORRELATION_WINDOW),
    )
    if known is not None:
        return await _join(conn, origin, known["id"], alert, received_at)
    await lock_capacity(conn, origin.tenant_id)
    if await jobs.count_waiting(conn, origin.tenant_id) >= max_waiting:
        raise QueueFull
    return await _open(conn, origin, environment, alert, received_at)


async def _join(conn: Conn, origin: Origin, incident: UUID, alert: Alert, received_at: datetime) -> Accepted:
    rank = SEVERITIES.index(alert.severity)
    await jobs.raise_severity(conn, origin.tenant_id, incident, rank)
    row = await fetch_one(
        conn,
        "UPDATE incidents SET alert_count = alert_count + 1, last_seen_at = greatest(last_seen_at, %s), "
        "severity = CASE WHEN severity_rank > %s THEN %s ELSE severity END "
        "WHERE tenant_id = %s AND id = %s RETURNING state, alert_count, severity",
        (received_at, rank, alert.severity, origin.tenant_id, incident),
    )
    assert row is not None
    await _record(
        conn,
        origin,
        incident,
        "alert.correlated",
        alert_count=row["alert_count"],
        severity=row["severity"],
    )
    return Accepted(incident, row["state"], correlated=True, alert_count=row["alert_count"])


async def _open(
    conn: Conn, origin: Origin, environment: str, alert: Alert, received_at: datetime
) -> Accepted:
    row = await fetch_one(
        conn,
        "INSERT INTO incidents (tenant_id, environment, fingerprint, service_hint, affected_route, severity, "
        "onset_at, first_seen_at, last_seen_at, window_seconds, correlation_bucket) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (
            origin.tenant_id,
            environment,
            alert.fingerprint,
            alert.service,
            alert.affected_route,
            alert.severity,
            datetime.fromtimestamp(alert.onset, UTC),
            received_at,
            received_at,
            alert.window_seconds,
            int(received_at.timestamp() // CORRELATION_WINDOW.total_seconds()),
        ),
    )
    assert row is not None
    incident: UUID = row["id"]
    await _record(conn, origin, incident, "incident.created", service=alert.service, severity=alert.severity)
    await _queue(conn, origin, incident, SEVERITIES.index(alert.severity))
    return Accepted(incident, "queued", correlated=False, alert_count=1)


async def cancel(conn: Conn, origin: Origin, incident: UUID) -> str | None:
    """Stop the investigation. Returns the incident's state, or None when there is nothing to stop.

    A waiting job stops here. A running one is asked to stop, and its worker confirms.
    """
    stopped = await jobs.request_cancel(conn, origin.tenant_id, incident)
    if stopped is None:
        return None
    if stopped == "running":
        await _record(conn, origin, incident, "investigation.cancel_requested")
        return "running"
    await set_state(conn, origin.tenant_id, incident, "cancelled")
    await _record(conn, origin, incident, "investigation.cancelled")
    return "cancelled"


async def investigate_again(conn: Conn, origin: Origin, incident: UUID) -> None:
    """Queue another investigation. It will add a report revision and leave the earlier ones alone."""
    row = await fetch_one(
        conn,
        "SELECT severity_rank, state FROM incidents WHERE tenant_id = %s AND id = %s FOR NO KEY UPDATE",
        (origin.tenant_id, incident),
    )
    assert row is not None
    if row["state"] in jobs.ACTIVE:
        raise InvestigationActive
    await set_state(conn, origin.tenant_id, incident, "queued")
    await _queue(conn, origin, incident, row["severity_rank"])


async def set_state(conn: Conn, tenant_id: UUID, incident: UUID, state: str) -> None:
    await conn.execute(
        "UPDATE incidents SET state = %s, updated_at = now() WHERE tenant_id = %s AND id = %s",
        (state, tenant_id, incident),
    )


async def _queue(conn: Conn, origin: Origin, incident: UUID, severity_rank: int) -> None:
    number = await jobs.enqueue(conn, origin.tenant_id, incident, severity_rank, origin.trace_id)
    await _record(conn, origin, incident, "investigation.queued", investigation=number)


async def _record(conn: Conn, origin: Origin, incident: UUID, type: str, **payload: object) -> None:
    await events.append(
        conn,
        tenant_id=origin.tenant_id,
        incident_id=incident,
        type=type,
        actor=origin.actor,
        trace_id=origin.trace_id,
        payload=payload,
    )
