"""Execute one model call with durable identity and contained provider failures."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Awaitable, Callable, Sequence

from pydantic import BaseModel

from sre_agent.domain.model_call import ModelCallRecord
from sre_agent.model.types import ModelClient, ModelRequest, ModelResult

log = logging.getLogger(__name__)
RecordCall = Callable[[ModelCallRecord], Awaitable[None]]


async def execute[ModelT: BaseModel](
    client: ModelClient,
    request: ModelRequest[ModelT],
    *,
    history: Sequence[ModelCallRecord] = (),
) -> ModelResult[ModelT]:
    """Return a recorded duplicate without provider I/O, or one newly identified attempt."""
    call_key = _call_key(request)
    if previous := next((record for record in history if record.call_key == call_key), None):
        return ModelResult(value=None, record=previous, duplicate=True)
    try:
        result = await client.complete(request)
    except Exception as error:  # the report must survive an unavailable or broken model provider
        log.warning("model %s call failed (%s)", request.operation, type(error).__name__)
        result = ModelResult(
            value=None,
            record=ModelCallRecord(
                operation=request.operation,
                model_id=client.model_id,
                model_revision=client.model_revision,
                prompt_revision=request.prompt_revision,
                status="error",
                error_code="model_unavailable",
            ),
        )
    return ModelResult(
        value=result.value,
        record=result.record.model_copy(update={"call_key": call_key}),
    )


def _call_key[ModelT: BaseModel](request: ModelRequest[ModelT]) -> str:
    """Stable across a resume with the same operation, attempt, template, and bounded input."""
    digest = hashlib.sha256()
    for value in (request.operation, request.prompt_revision, str(request.attempt), request.prompt):
        digest.update(value.encode())
        digest.update(b"\0")
    return digest.hexdigest()
