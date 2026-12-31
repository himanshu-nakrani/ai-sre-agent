"""Append-only model attempts, stored before a report so provenance survives a restart."""

from __future__ import annotations

from psycopg.types.json import Jsonb

from sre_agent.db.jobs import Job
from sre_agent.db.pool import Conn, fetch_all
from sre_agent.domain.model_call import ModelCallRecord


async def record(conn: Conn, job: Job, entry: ModelCallRecord) -> bool:
    """Append one attempt, returning false when its logical call was already recorded."""
    done = await conn.execute(
        "INSERT INTO model_calls (tenant_id, incident_id, job_id, seq, call_key, operation, model_id, "
        "model_revision, served_model, prompt_revision, status, input_tokens, output_tokens, cost_usd, "
        "error_code, invalid_citation_ids) "
        "SELECT %(tenant)s, %(incident)s, %(job)s, "
        "(SELECT coalesce(max(seq), 0) + 1 FROM model_calls "
        "WHERE tenant_id = %(tenant)s AND job_id = %(job)s), "
        "%(key)s, %(operation)s, %(model)s, %(revision)s, %(served)s, %(prompt)s, %(status)s, "
        "%(input)s, %(output)s, %(cost)s, %(error)s, %(invalid)s "
        "ON CONFLICT (tenant_id, job_id, call_key) WHERE call_key <> '' DO NOTHING",
        {
            "tenant": job.tenant_id,
            "incident": job.incident_id,
            "job": job.id,
            "key": entry.call_key,
            "operation": entry.operation,
            "model": entry.model_id,
            "revision": entry.model_revision,
            "served": entry.served_model,
            "prompt": entry.prompt_revision,
            "status": entry.status,
            "input": entry.input_tokens,
            "output": entry.output_tokens,
            "cost": entry.cost_usd,
            "error": entry.error_code,
            "invalid": Jsonb(entry.invalid_citation_ids),
        },
    )
    return done.rowcount == 1


async def load(conn: Conn, job: Job) -> tuple[ModelCallRecord, ...]:
    rows = await fetch_all(
        conn,
        "SELECT operation, call_key, model_id, model_revision, served_model, prompt_revision, status, "
        "input_tokens, output_tokens, cost_usd, error_code, invalid_citation_ids FROM model_calls "
        "WHERE tenant_id = %s AND job_id = %s ORDER BY seq",
        (job.tenant_id, job.id),
    )
    return tuple(ModelCallRecord.model_validate(row) for row in rows)
