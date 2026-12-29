"""The audit trail: who did what to an incident, in order (SPEC §7.5, §10). Append-only."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from sre_agent.db.pool import Conn, fetch_all

SCHEMA_REVISION = 1


async def append(
    conn: Conn,
    *,
    tenant_id: UUID,
    incident_id: UUID,
    type: str,
    actor: str,
    trace_id: str,
    payload: Mapping[str, Any],
) -> None:
    """Record one event in the caller's transaction. ``payload`` never holds notes, documents or secrets."""
    await conn.execute(
        """
        WITH incident AS (
          UPDATE incidents SET event_seq = event_seq + 1, updated_at = now()
          WHERE tenant_id = %(tenant)s AND id = %(incident)s RETURNING event_seq
        )
        INSERT INTO events (tenant_id, incident_id, schema_revision, sequence, type, actor, trace_id, payload)
        SELECT %(tenant)s, %(incident)s, %(schema)s, event_seq, %(type)s, %(actor)s, %(trace)s, %(payload)s
        FROM incident
        """,
        {
            "tenant": tenant_id,
            "incident": incident_id,
            "schema": SCHEMA_REVISION,
            "type": type,
            "actor": actor,
            "trace": trace_id,
            "payload": Jsonb(dict(payload)),
        },
    )


async def list_events(
    conn: Conn, tenant_id: UUID, incident_id: UUID, *, after: int, limit: int
) -> list[DictRow]:
    return await fetch_all(
        conn,
        "SELECT id, schema_revision, sequence, type, actor, trace_id, payload, created_at FROM events "
        "WHERE tenant_id = %s AND incident_id = %s AND sequence > %s ORDER BY sequence LIMIT %s",
        (tenant_id, incident_id, after, limit),
    )
