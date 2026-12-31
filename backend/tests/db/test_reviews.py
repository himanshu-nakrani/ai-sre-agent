"""Review persistence rules and their separation from immutable predictions."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from sre_agent.db import reviews
from sre_agent.db.incidents import Origin, accept_alert
from sre_agent.db.pool import Conn, Pool, fetch_all, fetch_one
from sre_agent.db.tenants import add_environment, create_tenant
from sre_agent.domain.alert import Alert
from sre_agent.domain.inventory import Inventory, Service
from tests.claims import SPEC
from tests.review_helpers import insert_report

SHOP = Inventory(
    services=(
        Service(name="frontend"),
        Service(name="checkoutservice", aliases=("checkout",)),
        Service(name="paymentservice", aliases=("payment",)),
    )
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
