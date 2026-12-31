"""Human review labels, kept separate from the immutable report prediction."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from psycopg.rows import DictRow

from sre_agent.db import events, incidents
from sre_agent.db.pool import Conn, fetch_all, fetch_one
from sre_agent.db.tenants import load_environment

Outcome = Literal["accepted", "corrected", "rejected"]
LabelProblem = Literal[
    "prediction_required",
    "final_label_required",
    "unexpected_final_label",
    "service_not_in_inventory",
    "label_matches_prediction",
]


class ReviewError(Exception):
    """A review rule refused the write; the API translates these to its error envelope."""


class ReportNotFound(ReviewError):
    pass


class ReviewNotFound(ReviewError):
    pass


class StaleRevision(ReviewError):
    pass


class ReviewExists(ReviewError):
    pass


class NotOriginalReviewer(ReviewError):
    pass


class InvalidLabel(ReviewError):
    def __init__(self, code: LabelProblem) -> None:
        super().__init__(code)
        self.code = code


async def create_review(
    conn: Conn,
    *,
    tenant_id: UUID,
    incident_id: UUID,
    reviewer_id: str,
    trace_id: str,
    report_revision: int,
    outcome: Outcome,
    final_service_label: str | None,
    handover_note: str | None,
) -> DictRow:
    """Insert one reviewer's label for the latest report. The caller holds the transaction."""
    duplicate = await fetch_one(
        conn,
        "SELECT 1 FROM reviews WHERE tenant_id = %s AND incident_id = %s "
        "AND report_revision = %s AND reviewer_id = %s",
        (tenant_id, incident_id, report_revision, reviewer_id),
    )
    if duplicate is not None:
        raise ReviewExists

    await incidents.lock_incident(conn, tenant_id, incident_id)
    latest = await _latest_report(conn, tenant_id, incident_id)
    if latest is None:
        raise ReportNotFound
    if latest["revision"] != report_revision:
        raise StaleRevision
    label = await _final_label(
        conn,
        tenant_id,
        latest["environment"],
        outcome,
        final_service_label,
        latest["suspected_service"],
    )
    row = await fetch_one(
        conn,
        "INSERT INTO reviews (tenant_id, incident_id, report_revision, reviewer_id, outcome, "
        "final_service_label, handover_note, trace_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (tenant_id, incident_id, report_revision, reviewer_id) DO NOTHING "
        "RETURNING id AS review_id, incident_id, report_revision, reviewer_id, outcome, "
        "final_service_label, handover_note, created_at, updated_at",
        (
            tenant_id,
            incident_id,
            report_revision,
            reviewer_id,
            outcome,
            label,
            handover_note,
            trace_id,
        ),
    )
    if row is None:
        raise ReviewExists
    await _record(conn, row, tenant_id, incident_id, reviewer_id, trace_id)
    return row


async def list_reviews(conn: Conn, tenant_id: UUID, incident_id: UUID) -> list[DictRow]:
    return await fetch_all(
        conn,
        "SELECT id AS review_id, incident_id, report_revision, reviewer_id, outcome, "
        "final_service_label, handover_note, created_at, updated_at FROM reviews "
        "WHERE tenant_id = %s AND incident_id = %s "
        "ORDER BY created_at DESC, report_revision DESC, reviewer_id, id",
        (tenant_id, incident_id),
    )


async def update_review(
    conn: Conn,
    *,
    tenant_id: UUID,
    incident_id: UUID,
    review_id: UUID,
    reviewer_id: str,
    trace_id: str,
    outcome: Outcome,
    final_service_label: str | None,
    handover_note: str | None,
) -> DictRow:
    """Replace a review's mutable fields, never its revision, reviewer, or the prediction."""
    await incidents.lock_incident(conn, tenant_id, incident_id)
    found = await fetch_one(
        conn,
        "SELECT r.reviewer_id, r.report_revision, i.environment, "
        "latest.revision AS latest_revision, latest.suspected_service "
        "FROM reviews r JOIN incidents i ON i.tenant_id = r.tenant_id AND i.id = r.incident_id "
        "JOIN LATERAL ("
        "SELECT revision, suspected_service FROM reports "
        "WHERE tenant_id = r.tenant_id AND incident_id = r.incident_id "
        "ORDER BY revision DESC LIMIT 1"
        ") latest ON true "
        "WHERE r.tenant_id = %s AND r.incident_id = %s AND r.id = %s FOR UPDATE OF r",
        (tenant_id, incident_id, review_id),
    )
    if found is None:
        raise ReviewNotFound
    if found["reviewer_id"] != reviewer_id:
        raise NotOriginalReviewer
    if found["latest_revision"] != found["report_revision"]:
        raise StaleRevision
    label = await _final_label(
        conn,
        tenant_id,
        found["environment"],
        outcome,
        final_service_label,
        found["suspected_service"],
    )
    row = await fetch_one(
        conn,
        "UPDATE reviews SET outcome = %s, final_service_label = %s, handover_note = %s, "
        "trace_id = %s, updated_at = now() "
        "WHERE tenant_id = %s AND incident_id = %s AND id = %s AND reviewer_id = %s "
        "RETURNING id AS review_id, incident_id, report_revision, reviewer_id, outcome, "
        "final_service_label, handover_note, created_at, updated_at",
        (
            outcome,
            label,
            handover_note,
            trace_id,
            tenant_id,
            incident_id,
            review_id,
            reviewer_id,
        ),
    )
    if row is None:
        raise ReviewNotFound
    await _record(conn, row, tenant_id, incident_id, reviewer_id, trace_id)
    return row


async def _latest_report(conn: Conn, tenant_id: UUID, incident_id: UUID) -> DictRow | None:
    return await fetch_one(
        conn,
        "SELECT i.environment, r.revision, r.suspected_service FROM incidents i "
        "JOIN reports r ON r.tenant_id = i.tenant_id AND r.incident_id = i.id "
        "WHERE i.tenant_id = %s AND i.id = %s ORDER BY r.revision DESC LIMIT 1",
        (tenant_id, incident_id),
    )


async def _final_label(
    conn: Conn,
    tenant_id: UUID,
    environment_name: str,
    outcome: Outcome,
    requested: str | None,
    predicted: str | None,
) -> str | None:
    if outcome == "accepted":
        if requested is not None:
            raise InvalidLabel("unexpected_final_label")
        if predicted is None:
            raise InvalidLabel("prediction_required")
        return predicted
    if outcome == "rejected":
        if requested is not None:
            raise InvalidLabel("unexpected_final_label")
        return None

    if requested is None:
        raise InvalidLabel("final_label_required")
    environment = await load_environment(conn, tenant_id, environment_name)
    assert environment is not None  # the incident's environment is protected by a foreign key
    label = environment.inventory.resolve(requested)
    if label is None:
        raise InvalidLabel("service_not_in_inventory")
    predicted_label = environment.inventory.resolve(predicted) if predicted is not None else None
    if label == (predicted_label or predicted):
        raise InvalidLabel("label_matches_prediction")
    return label


async def _record(
    conn: Conn,
    row: DictRow,
    tenant_id: UUID,
    incident_id: UUID,
    reviewer_id: str,
    trace_id: str,
) -> None:
    await events.append(
        conn,
        tenant_id=tenant_id,
        incident_id=incident_id,
        type="review.saved",
        actor=reviewer_id,
        trace_id=trace_id,
        payload={
            "review_id": str(row["review_id"]),
            "report_revision": row["report_revision"],
            "outcome": row["outcome"],
            "final_service_label": row["final_service_label"],
        },
    )
