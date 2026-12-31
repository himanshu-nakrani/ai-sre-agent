"""The review/handover HTTP contract, using only synthetic reports."""

from uuid import UUID, uuid4

import pytest

from sre_agent.db.tenants import issue_key
from tests.api.conftest import Api
from tests.review_helpers import insert_report

REVIEW_FIELDS = {
    "review_id",
    "incident_id",
    "report_revision",
    "reviewer_id",
    "outcome",
    "final_service_label",
    "handover_note",
    "created_at",
    "updated_at",
}


async def incident_with_report(
    api: Api, *, revision: int = 1, predicted_service: str | None = "checkoutservice"
) -> str:
    created = await api.alert()
    assert created.status_code == 202
    incident_id = created.json()["incident_id"]
    await add_report(api, incident_id, revision, predicted_service)
    return incident_id


async def add_report(
    api: Api, incident_id: str, revision: int, predicted_service: str | None = "checkoutservice"
) -> None:
    async with api.pool.connection() as conn:
        await insert_report(conn, api.acme.id, UUID(incident_id), revision, predicted_service)


async def post_review(
    api: Api,
    incident_id: str,
    body: dict[str, object],
    *,
    key: str | None = None,
    idempotency_key: str | None = None,
):
    headers = {} if idempotency_key is None else {"Idempotency-Key": idempotency_key}
    return await api.call(
        "POST", f"/v1/incidents/{incident_id}/reviews", key=key, json=body, headers=headers
    )


@pytest.mark.parametrize(
    ("outcome", "request_label", "stored_label"),
    [
        ("accepted", None, "checkoutservice"),
        ("corrected", "payment", "paymentservice"),
        ("rejected", None, None),
    ],
)
async def test_each_outcome_stores_its_own_final_label(
    api: Api, outcome: str, request_label: str | None, stored_label: str | None
) -> None:
    incident_id = await incident_with_report(api)
    answer = await post_review(
        api,
        incident_id,
        {
            "report_revision": 1,
            "outcome": outcome,
            "final_service_label": request_label,
            "handover_note": "Synthetic handover",
        },
    )
    assert answer.status_code == 201, answer.text
    review = answer.json()
    assert set(review) == REVIEW_FIELDS
    assert UUID(review["review_id"])
    assert review == {
        "review_id": review["review_id"],
        "incident_id": incident_id,
        "report_revision": 1,
        "reviewer_id": "acme-commander",
        "outcome": outcome,
        "final_service_label": stored_label,
        "handover_note": "Synthetic handover",
        "created_at": review["created_at"],
        "updated_at": review["updated_at"],
    }

    listed = await api.call(
        "GET", f"/v1/incidents/{incident_id}/reviews", key=api.acme.keys["viewer"]
    )
    assert listed.status_code == 200
    assert listed.json() == {"reviews": [review]}
    prediction = await api.one("SELECT suspected_service FROM reports WHERE incident_id = %s", incident_id)
    assert prediction["suspected_service"] == "checkoutservice"

    events = (await api.call("GET", f"/v1/incidents/{incident_id}/events")).json()["events"]
    saved = [event for event in events if event["type"] == "review.saved"]
    assert len(saved) == 1
    assert saved[0]["actor"] == "acme-commander"
    assert saved[0]["trace_id"] == answer.headers["x-correlation-id"]
    assert saved[0]["payload"]["review_id"] == review["review_id"]
    assert "handover_note" not in saved[0]["payload"]


async def test_edit_changes_only_the_review_and_appends_an_event(api: Api) -> None:
    incident_id = await incident_with_report(api)
    created = await post_review(api, incident_id, {"report_revision": 1, "outcome": "accepted"})
    review_id = created.json()["review_id"]
    before_report = await api.one(
        "SELECT row_to_json(r) AS row FROM reports r WHERE incident_id = %s", incident_id
    )
    before_hypothesis = await api.one(
        "SELECT row_to_json(h) AS row FROM hypotheses h WHERE incident_id = %s", incident_id
    )

    edited = await api.call(
        "PUT",
        f"/v1/incidents/{incident_id}/reviews/{review_id}",
        json={"outcome": "corrected", "final_service_label": "frontend", "handover_note": "Updated"},
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["outcome"] == "corrected"
    assert edited.json()["final_service_label"] == "frontend"
    assert edited.json()["handover_note"] == "Updated"
    assert edited.json()["reviewer_id"] == "acme-commander"
    assert edited.json()["created_at"] == created.json()["created_at"]
    after_report = await api.one(
        "SELECT row_to_json(r) AS row FROM reports r WHERE incident_id = %s", incident_id
    )
    assert after_report == before_report
    assert await api.one(
        "SELECT row_to_json(h) AS row FROM hypotheses h WHERE incident_id = %s", incident_id
    ) == before_hypothesis

    events = (await api.call("GET", f"/v1/incidents/{incident_id}/events")).json()["events"]
    saved = [event for event in events if event["type"] == "review.saved"]
    assert [event["sequence"] for event in saved] == list(
        range(saved[0]["sequence"], saved[0]["sequence"] + 2)
    )
    assert saved[-1]["trace_id"] == edited.headers["x-correlation-id"]


async def test_only_the_original_reviewer_can_edit(api: Api) -> None:
    incident_id = await incident_with_report(api)
    created = await post_review(api, incident_id, {"report_revision": 1, "outcome": "accepted"})
    review_id = created.json()["review_id"]
    async with api.pool.connection() as conn:
        other = await issue_key(conn, api.acme.id, actor="acme-other", role="commander")
    path = f"/v1/incidents/{incident_id}/reviews/{review_id}"
    body = {"outcome": "rejected", "final_service_label": None, "handover_note": None}

    refused = await api.call("PUT", path, key=other, json=body)
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "not_original_reviewer")
    viewer = await api.call("PUT", path, key=api.acme.keys["viewer"], json=body)
    assert (viewer.status_code, viewer.json()["error"]["code"]) == (403, "forbidden")
    source = await post_review(
        api, incident_id, {"report_revision": 1, "outcome": "rejected"}, key=api.acme.keys["source"]
    )
    assert (source.status_code, source.json()["error"]["code"]) == (403, "forbidden")

    edited = await api.call("PUT", path, json=body)
    assert edited.status_code == 200
    assert edited.json()["reviewer_id"] == "acme-commander"
    assert edited.json()["outcome"] == "rejected"
    source_list = await api.call(
        "GET", f"/v1/incidents/{incident_id}/reviews", key=api.acme.keys["source"]
    )
    assert source_list.status_code == 403


async def test_a_non_latest_revision_is_stale(api: Api) -> None:
    incident_id = await incident_with_report(api)
    await add_report(api, incident_id, 2, "paymentservice")
    answer = await post_review(api, incident_id, {"report_revision": 1, "outcome": "accepted"})
    assert (answer.status_code, answer.json()["error"]["code"]) == (409, "stale_revision")
    assert (await api.one("SELECT count(*) AS n FROM reviews"))["n"] == 0


async def test_editing_a_superseded_review_is_stale(api: Api) -> None:
    incident_id = await incident_with_report(api)
    created = await post_review(api, incident_id, {"report_revision": 1, "outcome": "accepted"})
    await add_report(api, incident_id, 2, "paymentservice")
    answer = await api.call(
        "PUT",
        f"/v1/incidents/{incident_id}/reviews/{created.json()['review_id']}",
        json={"outcome": "rejected"},
    )
    assert (answer.status_code, answer.json()["error"]["code"]) == (409, "stale_revision")
    stored = await api.one("SELECT outcome FROM reviews")
    assert stored["outcome"] == "accepted"


async def test_idempotent_replay_returns_the_original_response(api: Api) -> None:
    incident_id = await incident_with_report(api)
    key = str(uuid4())
    body = {"report_revision": 1, "outcome": "accepted", "handover_note": "Original"}
    first = await post_review(api, incident_id, body, idempotency_key=key)
    replay = await post_review(api, incident_id, body, idempotency_key=key)
    assert (first.status_code, replay.status_code) == (201, 201)
    assert replay.json() == first.json()
    assert (await api.one("SELECT count(*) AS n FROM reviews"))["n"] == 1

    review_id = first.json()["review_id"]
    edited = await api.call(
        "PUT",
        f"/v1/incidents/{incident_id}/reviews/{review_id}",
        json={"outcome": "corrected", "final_service_label": "frontend", "handover_note": "Edited"},
    )
    assert edited.status_code == 200
    replay_after_edit = await post_review(api, incident_id, body, idempotency_key=key)
    assert replay_after_edit.status_code == 201
    assert replay_after_edit.json() == first.json()
    assert (await api.one("SELECT outcome FROM reviews"))["outcome"] == "corrected"

    reused = await post_review(
        api, incident_id, {"report_revision": 1, "outcome": "rejected"}, idempotency_key=key
    )
    assert (reused.status_code, reused.json()["error"]["code"]) == (409, "idempotency_key_reused")
    duplicate = await post_review(api, incident_id, body, idempotency_key=str(uuid4()))
    assert (duplicate.status_code, duplicate.json()["error"]["code"]) == (409, "review_exists")
    assert (await api.one("SELECT count(*) AS n FROM reviews"))["n"] == 1
    assert (await api.one("SELECT count(*) AS n FROM events WHERE type = 'review.saved'"))["n"] == 2


async def test_cross_tenant_review_access_is_not_found(api: Api) -> None:
    incident_id = await incident_with_report(api)
    created = await post_review(api, incident_id, {"report_revision": 1, "outcome": "accepted"})
    review_id = created.json()["review_id"]
    rival = api.rival.keys["commander"]
    missing_id = str(uuid4())
    calls = [
        ("POST", f"/v1/incidents/{incident_id}/reviews", {"report_revision": 1, "outcome": "accepted"}),
        ("GET", f"/v1/incidents/{incident_id}/reviews", None),
        ("PUT", f"/v1/incidents/{incident_id}/reviews/{review_id}", {"outcome": "rejected"}),
    ]
    for method, path, body in calls:
        real = await api.call(method, path, key=rival, json=body)
        fake_path = path.replace(incident_id, missing_id)
        fake = await api.call(method, fake_path, key=rival, json=body)
        assert (real.status_code, fake.status_code) == (404, 404), (method, real.text)
        assert real.json()["error"] == fake.json()["error"]
    assert len((await api.call("GET", f"/v1/incidents/{incident_id}/reviews")).json()["reviews"]) == 1


@pytest.mark.parametrize(
    ("outcome", "label", "code"),
    [
        ("corrected", None, "final_label_required"),
        ("corrected", "unknown", "service_not_in_inventory"),
        ("corrected", "checkout", "label_matches_prediction"),
        ("accepted", "frontend", "unexpected_final_label"),
        ("rejected", "frontend", "unexpected_final_label"),
    ],
)
async def test_outcome_specific_label_rules(
    api: Api, outcome: str, label: str | None, code: str
) -> None:
    incident_id = await incident_with_report(api)
    answer = await post_review(
        api,
        incident_id,
        {"report_revision": 1, "outcome": outcome, "final_service_label": label},
    )
    assert (answer.status_code, answer.json()["error"]["code"]) == (422, code)
    assert (await api.one("SELECT count(*) AS n FROM reviews"))["n"] == 0


async def test_accepting_an_abstention_is_refused(api: Api) -> None:
    incident_id = await incident_with_report(api, predicted_service=None)
    answer = await post_review(api, incident_id, {"report_revision": 1, "outcome": "accepted"})
    assert (answer.status_code, answer.json()["error"]["code"]) == (422, "prediction_required")


async def test_review_identity_fields_cannot_come_from_the_body(api: Api) -> None:
    incident_id = await incident_with_report(api)
    answer = await post_review(
        api,
        incident_id,
        {
            "report_revision": 1,
            "outcome": "accepted",
            "tenant_id": str(api.rival.id),
            "reviewer_id": "someone-else",
            "trace_id": "forged",
        },
    )
    assert (answer.status_code, answer.json()["error"]["code"]) == (422, "invalid_request")
    assert (await api.one("SELECT count(*) AS n FROM reviews"))["n"] == 0


async def test_reviews_are_listed_newest_first(api: Api) -> None:
    incident_id = await incident_with_report(api)
    await post_review(api, incident_id, {"report_revision": 1, "outcome": "accepted"})
    await add_report(api, incident_id, 2, "paymentservice")
    await post_review(api, incident_id, {"report_revision": 2, "outcome": "accepted"})
    listed = await api.call(
        "GET", f"/v1/incidents/{incident_id}/reviews", key=api.acme.keys["viewer"]
    )
    assert [review["report_revision"] for review in listed.json()["reviews"]] == [2, 1]


async def test_an_incident_without_a_report_has_no_review_target(api: Api) -> None:
    incident_id = (await api.alert()).json()["incident_id"]
    answer = await post_review(api, incident_id, {"report_revision": 1, "outcome": "accepted"})
    assert (answer.status_code, answer.json()["error"]["code"]) == (404, "not_found")
