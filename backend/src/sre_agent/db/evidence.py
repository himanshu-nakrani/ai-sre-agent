"""What an investigation has seen, stored before anything is concluded from it (SPEC §5.3). Append-only."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from sre_agent.db.jobs import Job
from sre_agent.db.pool import Conn, fetch_all, fetch_one
from sre_agent.domain.observation import Observation
from sre_agent.domain.steps import Call, Evidence, Outcome


async def save_step(
    conn: Conn, job: Job, step: int, round: int, outcome: Outcome, *, actor: str = "unknown"
) -> int | None:
    """Store one tool call with what it showed. The caller holds the job, so nobody else is writing.

    Returns how many observations were new, or None when this step was stored before.
    """
    call = await fetch_one(
        conn,
        "INSERT INTO tool_calls (tenant_id, incident_id, seq, job_id, step, round, tool_name, reason, "
        "args_hash, args, status, error_code, message, latency_ms, data_until, actor, trace_id) "
        "SELECT %(tenant)s, %(incident)s, (SELECT coalesce(max(seq), 0) + 1 FROM tool_calls "
        "WHERE tenant_id = %(tenant)s AND incident_id = %(incident)s), %(job)s, %(step)s, %(round)s, "
        "%(tool)s, %(reason)s, %(hash)s, %(args)s, %(status)s, %(code)s, %(message)s, "
        "%(latency)s, %(until)s, %(actor)s, %(trace)s "
        "ON CONFLICT (tenant_id, job_id, step) DO NOTHING RETURNING seq",
        {
            "tenant": job.tenant_id,
            "incident": job.incident_id,
            "job": job.id,
            "step": step,
            "round": round,
            "tool": _storable(outcome.step.tool),
            "reason": _storable(outcome.step.reason),
            "hash": hashlib.sha256(json.dumps(outcome.step.args, sort_keys=True).encode()).digest(),
            "args": Jsonb(_storable(outcome.step.args)),
            "status": outcome.status,
            "code": outcome.error_code,
            "message": _storable(outcome.message),
            "latency": outcome.latency_ms,
            "until": _time(outcome.data_until),
            "actor": actor,
            "trace": job.trace_id,
        },
    )
    if call is None:
        return None
    new = await _not_yet_said(conn, job, round, outcome.observations)
    if new:
        await _store(conn, job, round, call["seq"], new)
    return len(new)


async def _not_yet_said(
    conn: Conn, job: Job, round: int, observations: list[Observation]
) -> list[Observation]:
    """Within a round the first answer to a question stands. A later round is kept when it says otherwise."""
    rows = await fetch_all(
        conn,
        "SELECT source, source_event_id, verdict, summary FROM observations "
        "WHERE tenant_id = %s AND incident_id = %s AND job_id = %s",
        (job.tenant_id, job.incident_id, job.id),
    )
    answered = {(row["source"], row["source_event_id"]) for row in rows}
    said = {
        (row["source"], _question(row["source_event_id"]), row["verdict"], row["summary"]) for row in rows
    }
    new = []
    for o in observations:
        asked = (o.source, _asked_in(job, round, o))
        if asked in answered or (o.source, o.source_event_id, o.verdict, _storable(o.summary)) in said:
            continue
        answered.add(asked)
        new.append(o)
    return new


async def _store(conn: Conn, job: Job, round: int, seq: int, observations: list[Observation]) -> None:
    row = await fetch_one(
        conn,
        "UPDATE incidents SET evidence_seq = evidence_seq + %s WHERE tenant_id = %s AND id = %s "
        "RETURNING evidence_seq",
        (len(observations), job.tenant_id, job.incident_id),
    )
    assert row is not None
    first = row["evidence_seq"] - len(observations) + 1
    async with conn.cursor() as cursor:
        await cursor.executemany(
            "INSERT INTO observations (tenant_id, incident_id, evidence_id, job_id, tool_seq, source, "
            "source_event_id, service, peer, signal, verdict, observed_at, window_start, window_end, "
            "first_at, last_at, summary, payload_ref, sample_size, partial, redacted, data) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [
                (
                    job.tenant_id,
                    job.incident_id,
                    f"ev_{number:04d}",
                    job.id,
                    seq,
                    o.source,
                    _asked_in(job, round, o),
                    o.service,
                    o.peer,
                    o.signal,
                    o.verdict,
                    _time(o.window_end if o.first is None else o.first),
                    _time(o.window_start),
                    _time(o.window_end),
                    _time(o.first),
                    _time(o.last),
                    _storable(o.summary),
                    o.payload_ref,
                    o.sample_size,
                    o.partial,
                    o.redacted,
                    Jsonb(_storable(o.data)),
                )
                for number, o in enumerate(observations, first)
            ],
        )


async def stored_steps(conn: Conn, job: Job) -> set[int]:
    rows = await fetch_all(
        conn, "SELECT step FROM tool_calls WHERE tenant_id = %s AND job_id = %s", (job.tenant_id, job.id)
    )
    return {row["step"] for row in rows}


async def load_evidence(conn: Conn, job: Job) -> Evidence:
    """All of it, in the order it was stored. Where a later round answered a question again, that answer."""
    calls = await fetch_all(
        conn,
        "SELECT tool_name, round, args, status, error_code, data_until FROM tool_calls "
        "WHERE tenant_id = %s AND job_id = %s ORDER BY step",
        (job.tenant_id, job.id),
    )
    rows = await fetch_all(
        conn,
        "SELECT evidence_id, source, source_event_id, service, peer, signal, verdict, window_start, "
        "window_end, first_at, last_at, summary, payload_ref, sample_size, partial, redacted, data "
        "FROM observations WHERE tenant_id = %s AND incident_id = %s AND job_id = %s "
        "ORDER BY tool_seq, length(evidence_id), evidence_id",
        (job.tenant_id, job.incident_id, job.id),
    )
    latest = {(row["source"], _question(row["source_event_id"])): row for row in rows}
    return Evidence(
        calls=tuple(
            Call(
                tool=row["tool_name"],
                round=row["round"],
                args=row["args"],
                status=row["status"],
                error_code=row["error_code"],
                data_until=_epoch(row["data_until"]),
            )
            for row in calls
        ),
        observations=tuple(_observation(row) for row in latest.values()),
    )


def _observation(row: DictRow) -> Observation:
    times = {
        "window_start": _epoch(row.pop("window_start")),
        "window_end": _epoch(row.pop("window_end")),
        "first": _epoch(row.pop("first_at")),
        "last": _epoch(row.pop("last_at")),
    }
    return Observation.model_validate({**row, **times, "source_event_id": _question(row["source_event_id"])})


# A question is asked anew by every investigation of an incident and may be asked again by a second round.
# SPEC §6 allows each source event once per incident, so the stored id says who asked: "2.1/cpu:>cart:…".


def _asked_in(job: Job, round: int, o: Observation) -> str:
    return f"{job.ordinal}.{round}/{o.source_event_id}"


def _question(stored: str) -> str:
    return stored.partition("/")[2]


def _storable[T](value: T) -> T:
    """Without NUL characters, which Postgres refuses. One in a log line must not cost the whole report."""
    clean: Any = value
    if isinstance(value, str):
        clean = value.replace("\x00", "")
    elif isinstance(value, dict):
        clean = {_storable(k): _storable(v) for k, v in value.items()}
    elif isinstance(value, list | tuple):
        clean = [_storable(v) for v in value]
    result: T = clean
    return result


def _time(ts: int | None) -> datetime | None:
    return None if ts is None else datetime.fromtimestamp(ts, UTC)


def _epoch(at: datetime | None) -> int | None:
    return None if at is None else int(at.timestamp())
