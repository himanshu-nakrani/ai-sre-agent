"""Links to stored trace samples (SPEC §10): short-lived, one sample each, and only for its own tenant."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Request, Response

from sre_agent.api.errors import ApiError, ErrorBody
from sre_agent.api.schemas import SampleOut
from sre_agent.samples import FolderSamples, S3Samples, SampleStore

log = logging.getLogger(__name__)

LINK_SECONDS = 300


async def sample_of(
    store: SampleStore | None, key: str | None, stored_at: datetime, now: datetime, *, days: int
) -> SampleOut | None:
    """What a reader of an observation may see of its sample. Never a reason to refuse the observation."""
    if key is None:
        return None
    delivery: Literal["api", "direct"] = "direct" if isinstance(store, S3Samples) else "api"
    left = int((stored_at + timedelta(days=days) - now).total_seconds())
    if left <= 0:
        return SampleOut(state="expired", delivery=delivery)
    if store is None:
        return SampleOut(state="unavailable", delivery=delivery)
    seconds = min(LINK_SECONDS, left)
    try:
        url = await store.link(key, now=now, seconds=seconds)
    except Exception:
        log.exception("could not sign a link to a sample")
        return SampleOut(state="unavailable", delivery=delivery)
    return SampleOut(
        state="available", delivery=delivery, url=url, url_expires_at=now + timedelta(seconds=seconds)
    )


def signed_links(store: FolderSamples) -> APIRouter:
    """Opens the links of a folder store. The signature is the credential, so this stays outside ``/v1``."""
    router = APIRouter(tags=["samples"], responses={status: {"model": ErrorBody} for status in (403, 404)})

    @router.get("/samples/{key:path}")
    async def sample(request: Request, key: str, expires: int, signature: str) -> Response:
        if not store.signed(key, expires, signature):
            raise ApiError(403, "invalid_link", "This link is not valid.")
        if request.app.state.clock().timestamp() >= expires:
            raise ApiError(403, "link_expired", "This link has expired. Read the observation again.")
        body = await store.read(key)
        if body is None:
            raise ApiError(404, "sample_expired", "This sample is no longer kept.")
        headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
        return Response(body, media_type="application/json", headers=headers)

    return router
