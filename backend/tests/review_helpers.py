"""Synthetic report rows for review tests; no telemetry export or model output is used."""

from uuid import UUID

from psycopg.types.json import Jsonb

from sre_agent.db.pool import Conn, fetch_one


async def insert_report(
    conn: Conn,
    tenant_id: UUID,
    incident_id: UUID,
    revision: int = 1,
    predicted_service: str | None = "checkoutservice",
) -> None:
    """Add a succeeded synthetic job and one complete report, or an abstention when no service is given."""
    async with conn.transaction():
        job = await fetch_one(
            conn,
            "INSERT INTO jobs_outbox (tenant_id, incident_id, job_type, ordinal, idempotency_key, "
            "severity_rank, state, trace_id) "
            "SELECT tenant_id, id, 'investigate', %(ordinal)s, %(key)s, 1, 'succeeded', 'synthetic-review' "
            "FROM incidents WHERE tenant_id = %(tenant)s AND id = %(incident)s RETURNING id",
            {
                "ordinal": revision + 1,
                "key": f"review-fixture:{tenant_id}:{incident_id}:{revision}",
                "tenant": tenant_id,
                "incident": incident_id,
            },
        )
        assert job is not None
        abstaining = predicted_service is None
        await conn.execute(
            "INSERT INTO reports (tenant_id, incident_id, revision, job_id, state, suspected_service, "
            "failure_mode, hypothesis, evidence_ids, counter_evidence_ids, alternatives, next_check, "
            "failed_sources, warnings, candidates, wall_time_ms, tool_failures, token_usage, cost_usd) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                tenant_id,
                incident_id,
                revision,
                job["id"],
                "insufficient_evidence" if abstaining else "complete",
                predicted_service,
                None if abstaining else "application_error",
                "Synthetic report",
                [] if abstaining else ["ev_0001"],
                [],
                [] if abstaining else ["Synthetic alternative"],
                Jsonb({"tool": "metric_window", "service": None, "query": "Synthetic", "args": {}})
                if abstaining
                else None,
                [],
                [],
                Jsonb([]),
                1,
                Jsonb([]),
                Jsonb({"input": 0, "output": 0}),
                0,
            ),
        )
        if predicted_service is not None:
            await conn.execute(
                "INSERT INTO hypotheses (tenant_id, incident_id, report_revision, rank, service, "
                "statement, confidence_band, evidence_ids, counter_evidence_ids, "
                "alternative_or_missing_check) "
                "VALUES (%s, %s, %s, 1, %s, 'Synthetic hypothesis', 'low', %s, %s, 'Synthetic check')",
                (tenant_id, incident_id, revision, predicted_service, ["ev_0001"], []),
            )
