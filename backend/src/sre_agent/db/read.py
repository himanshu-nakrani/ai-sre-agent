"""Queries behind the read endpoints. Every one of them starts with the tenant."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

from psycopg.rows import DictRow

from sre_agent.db.pool import Conn, fetch_all, fetch_one
from sre_agent.db.reports import list_revisions, read_report

_SUMMARY = """
  i.id AS incident_id, i.environment,
  (SELECT e.adapter FROM environments e WHERE e.tenant_id = i.tenant_id AND e.name = i.environment)
    AS telemetry_adapter,
  i.fingerprint, i.service_hint, i.affected_route, i.severity, i.state,
  i.onset_at, i.first_abnormal_at, i.first_seen_at, i.last_seen_at, i.alert_count,
  latest.suspected_service, latest.state AS report_state
"""
_QUEUE = """
  i.tenant_id = %(tenant)s AND (%(states)s::text[] IS NULL OR i.state = ANY(%(states)s))
  AND (%(environment)s::text IS NULL OR i.environment = %(environment)s)
"""
_LATEST = """
  LEFT JOIN LATERAL (
    SELECT r.suspected_service, r.state FROM reports r
    WHERE r.tenant_id = i.tenant_id AND r.incident_id = i.id ORDER BY r.revision DESC LIMIT 1
  ) latest ON true
"""


@asynccontextmanager
async def snapshot(conn: Conn) -> AsyncIterator[None]:
    """Several reads that agree with each other, whatever the workers commit meanwhile."""
    async with conn.transaction():
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        yield


async def list_incidents(
    conn: Conn,
    tenant_id: UUID,
    *,
    states: Sequence[str],
    environment: str | None,
    limit: int,
    offset: int,
) -> tuple[list[DictRow], int]:
    """The queue: most severe first, oldest first within a severity (SRE-06 AC1)."""
    values = {
        "tenant": tenant_id,
        "states": list(states) or None,
        "environment": environment,
        "limit": limit,
        "offset": offset,
    }
    rows = await fetch_all(
        conn,
        f"SELECT {_SUMMARY} FROM incidents i {_LATEST} WHERE {_QUEUE} "  # noqa: S608 - constants only
        "ORDER BY i.severity_rank, i.first_seen_at, i.id LIMIT %(limit)s OFFSET %(offset)s",
        values,
    )
    count = await fetch_one(conn, f"SELECT count(*) AS n FROM incidents i WHERE {_QUEUE}", values)  # noqa: S608
    assert count is not None
    return rows, count["n"]


async def incident_exists(conn: Conn, tenant_id: UUID, incident_id: UUID) -> bool:
    found = await fetch_one(
        conn, "SELECT 1 FROM incidents WHERE tenant_id = %s AND id = %s", (tenant_id, incident_id)
    )
    return found is not None


async def read_incident(
    conn: Conn, tenant_id: UUID, incident_id: UUID, revision: int | None = None
) -> dict[str, Any] | None:
    """The incident with one report, the latest by default, and the evidence that report was written from.

    Before the first report the evidence is whatever has been collected so far. None when the incident or the
    revision does not exist.
    """
    key = (tenant_id, incident_id)
    incident = await fetch_one(
        conn,
        f"SELECT {_SUMMARY}, i.window_seconds, i.event_seq AS event_sequence FROM incidents i {_LATEST} "  # noqa: S608
        "WHERE i.tenant_id = %s AND i.id = %s",
        key,
    )
    if incident is None:
        return None
    found = await read_report(conn, tenant_id, incident_id, revision)
    if found is None and revision is not None:
        return None
    job, report = found or (None, None)
    observations = await fetch_all(
        conn,
        "SELECT evidence_id, source, service, peer, signal, verdict, summary, observed_at, sample_size, "
        "partial, redacted FROM observations WHERE tenant_id = %s AND incident_id = %s "
        "AND job_id = coalesce(%s::uuid, (SELECT job_id FROM tool_calls WHERE tenant_id = %s "
        "                                 AND incident_id = %s ORDER BY seq DESC LIMIT 1)) "
        "ORDER BY length(evidence_id), evidence_id",
        (*key, job, *key),
    )
    calls = await fetch_all(
        conn,
        "SELECT seq, round, tool_name AS tool, reason, status, latency_ms, error_code, message, args, "
        "checkpointed_at AS at FROM tool_calls WHERE tenant_id = %s AND incident_id = %s ORDER BY seq",
        key,
    )
    return {
        **incident,
        "report": report,
        "report_revisions": await list_revisions(conn, tenant_id, incident_id),
        "observations": observations,
        "recent_changes": [
            {
                "service": o["service"],
                "kind": o["signal"],
                "at": o["observed_at"],
                "summary": o["summary"],
                "evidence_id": o["evidence_id"],
            }
            for o in observations
            if o["source"] == "change" and o["service"] is not None
        ],
        "tool_calls": calls,
    }


async def read_observation(
    conn: Conn, tenant_id: UUID, incident_id: UUID, evidence_id: str
) -> DictRow | None:
    return await fetch_one(
        conn,
        "SELECT evidence_id, source, service, peer, signal, verdict, summary, observed_at, window_start, "
        "window_end, first_at, last_at, sample_size, partial, redacted, payload_ref, data, created_at "
        "FROM observations "
        "WHERE tenant_id = %s AND incident_id = %s AND evidence_id = %s",
        (tenant_id, incident_id, evidence_id),
    )
