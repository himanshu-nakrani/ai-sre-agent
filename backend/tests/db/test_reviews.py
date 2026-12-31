"""Review persistence rules and their separation from immutable predictions."""

import asyncio
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest

from sre_agent.agent.assess import assess
from sre_agent.agent.wording import compose
from sre_agent.db import incidents, reviews
from sre_agent.db import investigations as worker
from sre_agent.db.incidents import Origin, accept_alert, investigate_again
from sre_agent.db.investigations import StoredLedger
from sre_agent.db.jobs import Job
from sre_agent.db.pool import Conn, Pool, fetch_all, fetch_one
from sre_agent.db.tenants import add_environment, create_tenant
from sre_agent.domain.alert import Alert
from sre_agent.domain.inventory import Inventory, Service
from sre_agent.domain.report import Provenance
from sre_agent.domain.steps import Evidence
from tests.claims import SPEC
from tests.review_helpers import insert_report

SHOP = Inventory(
    services=(
        Service(name="frontend"),
        Service(name="checkoutservice", aliases=("checkout",)),
        Service(name="paymentservice", aliases=("payment",)),
    )
)
WORKER_ALERT = Alert(
    fingerprint="worker-race", service="checkoutservice", onset=SPEC.onset, severity="high"
)
REPORT = compose(
    assess(WORKER_ALERT, SHOP, Evidence(), now=SPEC.end), provenance=Provenance(wall_time_ms=1)
)


@pytest.fixture
async def conn(pool: Pool):
    async with pool.connection() as opened:
        yield opened


@pytest.fixture
async def case(conn: Conn) -> tuple[UUID, UUID]:
    async with conn.transaction():
        tenant_id = await create_tenant(conn, "acme")
        await add_environment(conn, tenant_id, "shop", adapter="none", config={}, inventory=SHOP)
        accepted = await accept_alert(
            conn,
            Origin(tenant_id, "source", "trace-alert"),
            "shop",
            Alert(fingerprint="synthetic", service="checkout", onset=SPEC.onset, severity="high"),
            received_at=datetime.now(UTC),
            max_waiting=9,
        )
        await insert_report(conn, tenant_id, accepted.incident_id)
    return tenant_id, accepted.incident_id


@pytest.fixture
async def worker_case(pool: Pool) -> tuple[UUID, UUID, Job]:
    async with pool.connection() as conn, conn.transaction():
        tenant_id = await create_tenant(conn, "acme")
        await add_environment(conn, tenant_id, "shop", adapter="none", config={}, inventory=SHOP)
        accepted = await accept_alert(
            conn,
            Origin(tenant_id, "source", "trace-alert"),
            "shop",
            WORKER_ALERT,
            received_at=datetime.now(UTC),
            max_waiting=9,
        )
    first = await worker.begin(pool, "w1", 30)
    assert first is not None
    await StoredLedger(pool, first, "w1").conclude(REPORT, None)
    async with pool.connection() as conn, conn.transaction():
        await investigate_again(conn, Origin(tenant_id, "source", "trace-again"), accepted.incident_id)
    second = await worker.begin(pool, "w2", 30)
    assert second is not None
    return tenant_id, accepted.incident_id, second


async def create(conn: Conn, tenant_id: UUID, incident_id: UUID, **changes: object):
    values = {
        "tenant_id": tenant_id,
        "incident_id": incident_id,
        "reviewer_id": "reviewer",
        "trace_id": "trace-review",
        "report_revision": 1,
        "outcome": "accepted",
        "final_service_label": None,
        "handover_note": None,
    } | changes
    async with conn.transaction():
        return await reviews.create_review(conn, **values)


async def _commit_revision_two_during_review(
    pool: Pool,
    monkeypatch: pytest.MonkeyPatch,
    conn: Conn,
    job: Job,
    write: Callable[[], Coroutine[Any, Any, object]],
) -> object:
    """Commit revision 2 before the review's locked recheck, while it waits for the incident lock.

    Pausing after that recheck cannot let revision 2 commit: the common lock excludes that interleaving.
    """
    lock = incidents.lock_incident
    waiting = asyncio.Event()
    release = asyncio.Event()

    async def pause_review(locked_conn: Conn, tenant_id: UUID, incident_id: UUID) -> bool:
        if locked_conn is conn:
            waiting.set()
            await release.wait()
        return await lock(locked_conn, tenant_id, incident_id)

    monkeypatch.setattr(incidents, "lock_incident", pause_review)
    task = asyncio.create_task(write())
    try:
        await asyncio.wait_for(waiting.wait(), timeout=10)
        await StoredLedger(pool, job, "w2").conclude(REPORT, None)
    finally:
        release.set()
        result = await asyncio.gather(task, return_exceptions=True)
    return result[0]


async def test_create_list_and_edit_keep_the_prediction_separate(
    conn: Conn, case: tuple[UUID, UUID]
) -> None:
    tenant_id, incident_id = case
    before = await fetch_one(conn, "SELECT * FROM reports WHERE tenant_id = %s", (tenant_id,))
    created = await create(
        conn,
        tenant_id,
        incident_id,
        outcome="corrected",
        final_service_label="payment",
        handover_note="Synthetic note",
    )
    assert created["final_service_label"] == "paymentservice"
    assert created["reviewer_id"] == "reviewer"
    assert (await reviews.list_reviews(conn, tenant_id, incident_id)) == [created]
    assert await reviews.list_reviews(conn, uuid4(), incident_id) == []

    async with conn.transaction():
        edited = await reviews.update_review(
            conn,
            tenant_id=tenant_id,
            incident_id=incident_id,
            review_id=created["review_id"],
            reviewer_id="reviewer",
            trace_id="trace-edit",
            outcome="rejected",
            final_service_label=None,
            handover_note=None,
        )
    assert edited["outcome"] == "rejected"
    assert edited["final_service_label"] is None
    assert edited["created_at"] == created["created_at"]
    after = await fetch_one(conn, "SELECT * FROM reports WHERE tenant_id = %s", (tenant_id,))
    assert after == before

    saved = await fetch_all(
        conn, "SELECT actor, trace_id, payload FROM events WHERE type = 'review.saved' ORDER BY sequence"
    )
    assert [(row["actor"], row["trace_id"]) for row in saved] == [
        ("reviewer", "trace-review"),
        ("reviewer", "trace-edit"),
    ]
    assert all("handover_note" not in row["payload"] for row in saved)


async def test_duplicate_stale_and_original_reviewer_guards(
    conn: Conn, case: tuple[UUID, UUID]
) -> None:
    tenant_id, incident_id = case
    created = await create(conn, tenant_id, incident_id)
    with pytest.raises(reviews.ReviewExists):
        await create(conn, tenant_id, incident_id)

    with pytest.raises(reviews.NotOriginalReviewer):
        async with conn.transaction():
            await reviews.update_review(
                conn,
                tenant_id=tenant_id,
                incident_id=incident_id,
                review_id=created["review_id"],
                reviewer_id="someone-else",
                trace_id="trace-other",
                outcome="rejected",
                final_service_label=None,
                handover_note=None,
            )

    await insert_report(conn, tenant_id, incident_id, 2, "paymentservice")
    with pytest.raises(reviews.StaleRevision):
        await create(conn, tenant_id, incident_id, reviewer_id="another")
    with pytest.raises(reviews.StaleRevision):
        async with conn.transaction():
            await reviews.update_review(
                conn,
                tenant_id=tenant_id,
                incident_id=incident_id,
                review_id=created["review_id"],
                reviewer_id="reviewer",
                trace_id="trace-stale",
                outcome="rejected",
                final_service_label=None,
                handover_note=None,
            )
    with pytest.raises(reviews.ReviewNotFound):
        async with conn.transaction():
            await reviews.update_review(
                conn,
                tenant_id=uuid4(),
                incident_id=incident_id,
                review_id=created["review_id"],
                reviewer_id="reviewer",
                trace_id="trace-tenant",
                outcome="rejected",
                final_service_label=None,
                handover_note=None,
            )


async def test_create_rechecks_revision_after_report_commits_while_waiting(
    conn: Conn,
    pool: Pool,
    worker_case: tuple[UUID, UUID, Job],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id, incident_id, job = worker_case

    async def write() -> object:
        return await create(conn, tenant_id, incident_id, outcome="rejected")

    result = await _commit_revision_two_during_review(pool, monkeypatch, conn, job, write)

    assert isinstance(result, reviews.StaleRevision)
    assert await fetch_one(conn, "SELECT count(*) AS n FROM reviews") == {"n": 0}
    review_events = await fetch_one(conn, "SELECT count(*) AS n FROM events WHERE type = 'review.saved'")
    assert review_events == {"n": 0}
    assert await fetch_one(conn, "SELECT count(*) AS n FROM reports") == {"n": 2}


async def test_edit_rechecks_revision_after_report_commits_while_waiting(
    conn: Conn,
    pool: Pool,
    worker_case: tuple[UUID, UUID, Job],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id, incident_id, job = worker_case
    created = await create(conn, tenant_id, incident_id, outcome="rejected")

    async def write() -> None:
        async with conn.transaction():
            await reviews.update_review(
                conn,
                tenant_id=tenant_id,
                incident_id=incident_id,
                review_id=created["review_id"],
                reviewer_id="reviewer",
                trace_id="trace-stale-edit",
                outcome="rejected",
                final_service_label=None,
                handover_note="must not be stored",
            )

    result = await _commit_revision_two_during_review(pool, monkeypatch, conn, job, write)

    assert isinstance(result, reviews.StaleRevision)
    assert await fetch_one(conn, "SELECT count(*) AS n FROM reviews") == {"n": 1}
    review_events = await fetch_one(conn, "SELECT count(*) AS n FROM events WHERE type = 'review.saved'")
    assert review_events == {"n": 1}
    assert await fetch_one(conn, "SELECT count(*) AS n FROM reports") == {"n": 2}
    stored = await fetch_one(
        conn,
        "SELECT outcome, handover_note, updated_at FROM reviews WHERE id = %s",
        (created["review_id"],),
    )
    assert stored == {
        "outcome": "rejected",
        "handover_note": None,
        "updated_at": created["updated_at"],
    }
