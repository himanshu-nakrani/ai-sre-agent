"""The HTTP API (SPEC §7). Handlers check, call one storage function and answer; the rules live below them."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Never
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Path, Query, Request, Response
from fastapi.routing import APIRoute
from psycopg.rows import DictRow

from sre_agent.api.auth import Principal, allow, authenticate
from sre_agent.api.errors import ApiError, ErrorBody, correlation_id
from sre_agent.api.idempotency import once
from sre_agent.api.samples import sample_of
from sre_agent.api.schemas import (
    AlertAccepted,
    AlertIn,
    Environments,
    Events,
    IncidentDetail,
    IncidentList,
    IncidentState,
    Me,
    ObservationDetail,
    ReviewEdit,
    ReviewIn,
    ReviewList,
    ReviewOut,
    State,
)
from sre_agent.db import incidents, read, reviews
from sre_agent.db.events import list_events
from sre_agent.db.incidents import InvestigationActive, Origin, QueueFull
from sre_agent.db.pool import Conn, Pool
from sre_agent.db.tenants import count_use, list_environments, load_environment
from sre_agent.domain.alert import Alert
from sre_agent.settings import Settings

MAX_BODY = 64 * 1024
CLOCK_SKEW = timedelta(minutes=5)

Clock = Callable[[], datetime]


class SecuredRoute(APIRoute):
    """Checks the credential before anything else is read, so no route can forget to."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()

        async def secured(request: Request) -> Response:
            async with connect(request) as conn:
                request.state.principal = await authenticate(conn, request.headers.get("authorization"))
            await _bound_body(request)
            return await handle(request)

        return secured


async def _bound_body(request: Request) -> None:
    size = 0
    chunks: list[bytes] = []
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY:
            raise ApiError(400, "body_too_large", f"The body may not exceed {MAX_BODY // 1024} KiB.")
        chunks.append(chunk)
    request._body = b"".join(chunks)  # where Starlette caches a body it has already read


ERRORS: dict[int | str, dict[str, Any]] = {
    status: {"model": ErrorBody} for status in (400, 401, 403, 404, 409, 422, 429, 503)
}
router = APIRouter(prefix="/v1", route_class=SecuredRoute, responses=ERRORS)

Sender = Annotated[Principal, Depends(allow("alert:send"))]
Reader = Annotated[Principal, Depends(allow("incident:read"))]
Manager = Annotated[Principal, Depends(allow("incident:manage"))]
Reviewer = Annotated[Principal, Depends(allow("review:write"))]
IdempotencyKey = Annotated[str | None, Header(alias="Idempotency-Key")]


@asynccontextmanager
async def connect(request: Request) -> AsyncIterator[Conn]:
    pool: Pool = request.app.state.pool
    async with pool.connection() as conn:
        yield conn


@router.get("/me", tags=["access"])
async def who_am_i(request: Request) -> Me:
    me: Principal = request.state.principal
    return Me(tenant=me.tenant, actor=me.actor, role=me.role, permissions=sorted(me.permissions))


@router.get("/environments", tags=["access"])
async def environments(request: Request, me: Reader) -> Environments:
    async with connect(request) as conn:
        return Environments.model_validate({"environments": await list_environments(conn, me.tenant_id)})


# --- alerts and incidents ----------------------------------------------------


@router.post("/incidents", status_code=202, tags=["incidents"])
async def send_alert(
    request: Request, body: AlertIn, me: Sender, idempotency_key: IdempotencyKey = None
) -> AlertAccepted:
    """Open an incident for an alert, or count it towards the incident it belongs to (SRE-01)."""
    settings: Settings = request.app.state.settings
    clock: Clock = request.app.state.clock
    async with connect(request) as conn:
        await _limit_rate(conn, me, clock(), settings.alerts_per_minute)

        async def work() -> dict[str, Any]:
            environment = await load_environment(conn, me.tenant_id, body.environment)
            if environment is None:
                raise ApiError(422, "unknown_environment", "This tenant has no environment with that name.")
            service = environment.inventory.resolve(body.service)
            if service is None:
                raise ApiError(
                    422, "service_not_in_inventory", "That service is not in the environment's inventory."
                )
            alert = Alert(
                fingerprint=body.fingerprint,
                service=service,
                onset=int(body.onset.timestamp()),
                severity=body.severity,
                affected_route=body.affected_route,
                window_seconds=body.window_seconds,
            )
            await incidents.lock_fingerprint(conn, me.tenant_id, body.environment, alert.fingerprint)
            received_at = clock()  # read under the lock, so alerts are counted in the order they are timed
            if body.onset > received_at + CLOCK_SKEW:
                raise ApiError(422, "onset_in_the_future", "The onset is later than now.")
            try:
                accepted = await incidents.accept_alert(
                    conn,
                    _origin(request, me),
                    body.environment,
                    alert,
                    received_at=received_at,
                    max_waiting=settings.max_waiting_jobs,
                )
            except QueueFull:
                raise ApiError(
                    503,
                    "queue_full",
                    "Too many investigations are waiting. Send the alert again later.",
                    headers={"Retry-After": "30"},
                ) from None
            return AlertAccepted(
                incident_id=accepted.incident_id,
                state=accepted.state,
                correlated=accepted.correlated,
                alert_count=accepted.alert_count,
            ).model_dump(mode="json")

        async with conn.transaction():
            answer = await once(conn, me.tenant_id, "alerts", idempotency_key, body.model_dump_json(), work)
    return AlertAccepted.model_validate(answer)


@router.get("/incidents", tags=["incidents"])
async def queue(
    request: Request,
    me: Reader,
    state: Annotated[list[State] | None, Query()] = None,
    environment: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
) -> IncidentList:
    """The queue: most severe first, oldest first within a severity (SRE-06 AC1)."""
    async with connect(request) as conn, read.snapshot(conn):
        rows, total = await read.list_incidents(
            conn, me.tenant_id, states=state or (), environment=environment, limit=limit, offset=offset
        )
    return IncidentList.model_validate({"incidents": rows, "total": total})


@router.get("/incidents/{incident_id}", tags=["incidents"])
async def incident(
    request: Request, me: Reader, incident_id: UUID, revision: Annotated[int | None, Query(ge=1)] = None
) -> IncidentDetail:
    async with connect(request) as conn, read.snapshot(conn):
        found = await read.read_incident(conn, me.tenant_id, incident_id, revision)
    if found is None:
        raise _unknown_incident()
    return IncidentDetail.model_validate(found)


@router.get("/incidents/{incident_id}/observations/{evidence_id}", tags=["incidents"])
async def observation(
    request: Request, me: Reader, incident_id: UUID, evidence_id: Annotated[str, Path(max_length=20)]
) -> ObservationDetail:
    async with connect(request) as conn:
        found = await read.read_observation(conn, me.tenant_id, incident_id, evidence_id)
    if found is None:
        raise ApiError(404, "not_found", "There is no such observation.")
    app, stored_at = request.app.state, found["created_at"]
    days = app.settings.sample_days
    sample = await sample_of(app.samples, found["payload_ref"], stored_at, app.clock(), days=days)
    return ObservationDetail.model_validate({**found, "sample": sample})


@router.get("/incidents/{incident_id}/events", tags=["incidents"])
async def events(
    request: Request,
    me: Reader,
    incident_id: UUID,
    after_sequence: Annotated[int, Query(ge=0, le=2_000_000_000)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> Events:
    async with connect(request) as conn:
        await _must_exist(conn, me, incident_id)
        rows = await list_events(conn, me.tenant_id, incident_id, after=after_sequence, limit=limit)
    return Events.model_validate({"events": rows})


# --- reviews and handover ----------------------------------------------------


@router.post("/incidents/{incident_id}/reviews", status_code=201, tags=["reviews"])
async def save_review(
    request: Request,
    incident_id: UUID,
    body: ReviewIn,
    me: Reviewer,
    idempotency_key: IdempotencyKey = None,
) -> ReviewOut:
    async with connect(request) as conn, conn.transaction():
        await _must_exist(conn, me, incident_id)

        async def work() -> dict[str, Any]:
            return await _review_result(
                reviews.create_review(
                    conn,
                    tenant_id=me.tenant_id,
                    incident_id=incident_id,
                    reviewer_id=me.actor,
                    trace_id=correlation_id(request),
                    report_revision=body.report_revision,
                    outcome=body.outcome,
                    final_service_label=body.final_service_label,
                    handover_note=body.handover_note,
                )
            )

        answer = await once(
            conn, me.tenant_id, f"reviews:{incident_id}", idempotency_key, body.model_dump_json(), work
        )
    return ReviewOut.model_validate(answer)


@router.get("/incidents/{incident_id}/reviews", tags=["reviews"])
async def review_list(request: Request, incident_id: UUID, me: Reader) -> ReviewList:
    async with connect(request) as conn:
        await _must_exist(conn, me, incident_id)
        rows = await reviews.list_reviews(conn, me.tenant_id, incident_id)
    return ReviewList.model_validate({"reviews": rows})


@router.put("/incidents/{incident_id}/reviews/{review_id}", tags=["reviews"])
async def edit_review(
    request: Request,
    incident_id: UUID,
    review_id: str,
    me: Reviewer,
    body: ReviewEdit | None = None,
    idempotency_key: IdempotencyKey = None,
) -> ReviewOut:
    async with connect(request) as conn, conn.transaction():
        await _must_exist(conn, me, incident_id)
        try:
            parsed_review_id = UUID(review_id)
        except ValueError:
            raise _unknown_review() from None
        if body is None:
            raise ApiError(422, "invalid_request", "Some fields are missing or wrong.")

        async def work() -> dict[str, Any]:
            return await _review_result(
                reviews.update_review(
                    conn,
                    tenant_id=me.tenant_id,
                    incident_id=incident_id,
                    review_id=parsed_review_id,
                    reviewer_id=me.actor,
                    trace_id=correlation_id(request),
                    outcome=body.outcome,
                    final_service_label=body.final_service_label,
                    handover_note=body.handover_note,
                )
            )

        answer = await once(
            conn,
            me.tenant_id,
            f"review:{incident_id}:{parsed_review_id}",
            idempotency_key,
            body.model_dump_json(),
            work,
        )
    return ReviewOut.model_validate(answer)


# --- what a commander may do to an investigation -----------------------------


@router.post("/incidents/{incident_id}/cancel", status_code=202, tags=["investigations"])
async def cancel(
    request: Request, me: Manager, incident_id: UUID, idempotency_key: IdempotencyKey = None
) -> IncidentState:
    """Stop the investigation. A running one stops at its next step and then shows as cancelled."""

    async def work(conn: Conn) -> str:
        state = await incidents.cancel(conn, _origin(request, me), incident_id)
        if state is None:
            raise ApiError(409, "nothing_to_cancel", "No investigation is active for this incident.")
        return state

    return await _change(request, me, incident_id, "cancel", idempotency_key, work)


@router.post("/incidents/{incident_id}/investigations", status_code=202, tags=["investigations"])
async def investigate_again(
    request: Request, me: Manager, incident_id: UUID, idempotency_key: IdempotencyKey = None
) -> IncidentState:
    """Investigate once more. The result is a new report revision; earlier ones stay as they are."""

    async def work(conn: Conn) -> str:
        try:
            await incidents.investigate_again(conn, _origin(request, me), incident_id)
        except InvestigationActive:
            raise ApiError(
                409, "investigation_active", "This incident is being investigated already."
            ) from None
        return "queued"

    return await _change(request, me, incident_id, "investigate", idempotency_key, work)


async def _change(
    request: Request,
    me: Principal,
    incident_id: UUID,
    action: str,
    idempotency_key: str | None,
    work: Callable[[Conn], Awaitable[str]],
) -> IncidentState:
    async with connect(request) as conn, conn.transaction():
        await _must_exist(conn, me, incident_id)

        async def answer() -> dict[str, Any]:
            return {"incident_id": str(incident_id), "state": await work(conn)}

        done = await once(conn, me.tenant_id, f"{action}:{incident_id}", idempotency_key, "", answer)
    return IncidentState.model_validate(done)


# --- shared ------------------------------------------------------------------


_LABEL_MESSAGES = {
    "prediction_required": "This report has no predicted service to accept.",
    "final_label_required": "A correction requires a final service label.",
    "unexpected_final_label": "Accepted and rejected reviews must not include a final service label.",
    "service_not_in_inventory": "That service is not in the environment's inventory.",
    "label_matches_prediction": "A corrected label must differ from the predicted service.",
}


async def _review_result(call: Awaitable[DictRow]) -> dict[str, Any]:
    try:
        row = await call
    except reviews.ReviewError as exc:
        _raise_review_error(exc)
    return ReviewOut.model_validate(row).model_dump(mode="json")


def _raise_review_error(exc: reviews.ReviewError) -> Never:
    if isinstance(exc, reviews.ReportNotFound):
        raise ApiError(404, "not_found", "There is no report to review.") from None
    if isinstance(exc, reviews.ReviewNotFound):
        raise _unknown_review() from None
    if isinstance(exc, reviews.StaleRevision):
        raise ApiError(409, "stale_revision", "Reviews must target the latest report revision.") from None
    if isinstance(exc, reviews.ReviewExists):
        raise ApiError(
            409, "review_exists", "This reviewer has already reviewed this report revision."
        ) from None
    if isinstance(exc, reviews.NotOriginalReviewer):
        raise ApiError(
            403, "not_original_reviewer", "Only the original reviewer may edit this review."
        ) from None
    if isinstance(exc, reviews.InvalidLabel):
        raise ApiError(422, exc.code, _LABEL_MESSAGES[exc.code]) from None
    raise AssertionError(f"Unhandled review error: {type(exc).__name__}") from exc


def _origin(request: Request, me: Principal) -> Origin:
    return Origin(tenant_id=me.tenant_id, actor=me.actor, trace_id=correlation_id(request))


def _unknown_incident() -> ApiError:
    return ApiError(404, "not_found", "There is no such incident.")


def _unknown_review() -> ApiError:
    return ApiError(404, "not_found", "There is no such review.")

async def _must_exist(conn: Conn, me: Principal, incident_id: UUID) -> None:
    """An incident of another tenant and one that never existed are the same answer."""
    if not await read.incident_exists(conn, me.tenant_id, incident_id):
        raise _unknown_incident()


async def _limit_rate(conn: Conn, me: Principal, now: datetime, per_minute: int) -> None:
    if await count_use(conn, me.key_id, now) > per_minute:
        wait = 60 - now.astimezone(UTC).second
        raise ApiError(
            429,
            "rate_limited",
            f"This credential may send {per_minute} alerts a minute.",
            headers={"Retry-After": str(wait)},
        )
