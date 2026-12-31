"""Report revisions. A revision is written once and never changes (SRE-05 AC1, SRE-07 AC1)."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from sre_agent.db.jobs import Job
from sre_agent.db.pool import Conn, fetch_all, fetch_one
from sre_agent.domain.report import Report


class InvalidCitationError(ValueError):
    """A report cited an observation outside the investigation that produced it."""


async def save_report(conn: Conn, job: Job, report: Report) -> int:
    """Write the job's one report. The caller holds the job. A second report for a job is an error."""
    made = report.provenance
    await _check_citations(conn, job, report)
    row = await fetch_one(
        conn,
        "INSERT INTO reports (tenant_id, incident_id, revision, job_id, state, suspected_service, "
        "failure_mode, hypothesis, fault_start, fault_end, evidence_ids, counter_evidence_ids, alternatives, "
        "next_check, failed_sources, cut_short, warnings, candidates, data_as_of, model_id, model_revision, "
        "served_model, prompt_revision, wall_time_ms, tool_failures, token_usage, cost_usd, model_calls) "
        "SELECT %(tenant)s, %(incident)s, "
        "(SELECT count(*) + 1 FROM reports WHERE tenant_id = %(tenant)s AND incident_id = %(incident)s), "
        "%(job)s, %(state)s, %(suspect)s, %(mode)s, %(hypothesis)s, %(start)s, %(end)s, %(evidence)s, "
        "%(counter)s, %(alternatives)s, %(next)s, %(failed)s, %(cut)s, %(warnings)s, %(candidates)s, "
        "%(as_of)s, %(model)s, %(model_revision)s, %(served)s, %(prompt)s, %(wall)s, %(failures)s, "
        "%(tokens)s, %(cost)s, %(calls)s "
        "RETURNING revision",
        {
            "tenant": job.tenant_id,
            "incident": job.incident_id,
            "job": job.id,
            "state": report.state,
            "suspect": report.suspected_service,
            "mode": report.failure_mode,
            "hypothesis": report.hypothesis,
            "start": report.fault_interval.start,
            "end": report.fault_interval.end,
            "evidence": list(report.evidence_ids),
            "counter": list(report.counter_evidence_ids),
            "alternatives": list(report.alternatives),
            "next": None if report.next_check is None else Jsonb(report.next_check.model_dump(mode="json")),
            "failed": list(report.failed_sources),
            "cut": report.cut_short,
            "warnings": list(report.warnings),
            "candidates": Jsonb([c.model_dump(mode="json") for c in report.candidates]),
            "as_of": report.data_as_of,
            "model": made.model_id,
            "model_revision": made.model_revision,
            "served": made.served_model,
            "prompt": made.prompt_revision,
            "wall": made.wall_time_ms,
            "failures": Jsonb([f.model_dump() for f in made.tool_failures]),
            "tokens": Jsonb(made.token_usage),
            "cost": made.cost_usd,
            "calls": Jsonb([call.model_dump(mode="json") for call in made.model_calls]),
        },
    )
    assert row is not None
    revision: int = row["revision"]
    async with conn.cursor() as cursor:
        await cursor.executemany(
            "INSERT INTO hypotheses (tenant_id, incident_id, report_revision, rank, service, fault_start, "
            "fault_end, statement, confidence_band, evidence_ids, counter_evidence_ids, "
            "alternative_or_missing_check) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [
                (
                    job.tenant_id,
                    job.incident_id,
                    revision,
                    h.rank,
                    h.service,
                    h.fault_interval.start,
                    h.fault_interval.end,
                    h.statement,
                    h.confidence_band,
                    list(h.evidence_ids),
                    list(h.counter_evidence_ids),
                    h.alternative_or_missing_check,
                )
                for h in report.hypotheses
            ],
        )
    return revision


async def _check_citations(conn: Conn, job: Job, report: Report) -> None:
    cited = set(report.evidence_ids) | set(report.counter_evidence_ids)
    for hypothesis in report.hypotheses:
        cited.update(hypothesis.evidence_ids)
        cited.update(hypothesis.counter_evidence_ids)
    if not cited:
        return
    rows = await fetch_all(
        conn,
        "SELECT evidence_id FROM observations WHERE tenant_id = %s AND incident_id = %s AND job_id = %s "
        "AND evidence_id = ANY(%s)",
        (job.tenant_id, job.incident_id, job.id, sorted(cited)),
    )
    found = {row["evidence_id"] for row in rows}
    if missing := sorted(cited - found):
        raise InvalidCitationError(
            f"report cites observations outside this investigation: {', '.join(missing)}"
        )


async def report_of_job(conn: Conn, job: Job) -> int | None:
    row = await fetch_one(
        conn, "SELECT revision FROM reports WHERE tenant_id = %s AND job_id = %s", (job.tenant_id, job.id)
    )
    return None if row is None else row["revision"]


async def read_report(
    conn: Conn, tenant_id: UUID, incident_id: UUID, revision: int | None = None
) -> tuple[UUID, dict[str, Any]] | None:
    """One revision, the latest by default, with the id of the job that wrote it."""
    row = await fetch_one(
        conn,
        "SELECT * FROM reports WHERE tenant_id = %s AND incident_id = %s "
        "AND (%s::int IS NULL OR revision = %s) ORDER BY revision DESC LIMIT 1",
        (tenant_id, incident_id, revision, revision),
    )
    if row is None:
        return None
    hypotheses = await fetch_all(
        conn,
        "SELECT rank, service, fault_start, fault_end, statement, confidence_band, evidence_ids, "
        "counter_evidence_ids, alternative_or_missing_check FROM hypotheses "
        "WHERE tenant_id = %s AND incident_id = %s AND report_revision = %s ORDER BY rank",
        (tenant_id, incident_id, row["revision"]),
    )
    return row["job_id"], _assemble(row, hypotheses)


async def list_revisions(conn: Conn, tenant_id: UUID, incident_id: UUID) -> list[int]:
    rows = await fetch_all(
        conn,
        "SELECT revision FROM reports WHERE tenant_id = %s AND incident_id = %s ORDER BY revision",
        (tenant_id, incident_id),
    )
    return [row["revision"] for row in rows]


_SAME = (
    "incident_id",
    "revision",
    "created_at",
    "state",
    "suspected_service",
    "failure_mode",
    "hypothesis",
    "evidence_ids",
    "counter_evidence_ids",
    "alternatives",
    "next_check",
    "failed_sources",
    "cut_short",
    "warnings",
    "candidates",
    "data_as_of",
)
_PROVENANCE = (
    "wall_time_ms",
    "tool_failures",
    "model_id",
    "model_revision",
    "served_model",
    "prompt_revision",
    "token_usage",
    "cost_usd",
    "model_calls",
)


def _interval(row: DictRow) -> dict[str, Any]:
    return {"start": row["fault_start"], "end": row["fault_end"]}


def _assemble(row: DictRow, hypotheses: list[DictRow]) -> dict[str, Any]:
    kept = ("rank", "service", "statement", "confidence_band", "evidence_ids", "counter_evidence_ids")
    return {
        **{name: row[name] for name in _SAME},
        "fault_interval": _interval(row),
        "hypotheses": [
            {
                **{name: h[name] for name in kept},
                "fault_interval": _interval(h),
                "alternative_or_missing_check": h["alternative_or_missing_check"],
            }
            for h in hypotheses
        ],
        "provenance": {name: row[name] for name in _PROVENANCE},
    }
