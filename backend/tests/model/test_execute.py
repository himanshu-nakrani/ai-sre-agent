"""Resume identity and failure containment at the single model execution boundary."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, cast

import pytest
from pydantic import BaseModel

from sre_agent.domain.model_call import ModelCallRecord
from sre_agent.model.execute import execute
from sre_agent.model.types import ModelRequest, ModelResult


class Output(BaseModel):
    answer: str


class FakeClient:
    model_id = "fake-model"
    model_revision = "fake-revision"
    gateway_identity = "https://gateway.test"

    def __init__(self, *, error: Exception | None = None, call_key: str = "") -> None:
        self.error = error
        self.call_key = call_key
        self.requests: list[ModelRequest[Any]] = []

    async def complete[ModelT: BaseModel](self, request: ModelRequest[ModelT]) -> ModelResult[ModelT]:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        record = ModelCallRecord(
            operation=request.operation,
            model_id=self.model_id,
            model_revision=self.model_revision,
            prompt_revision=request.prompt_revision,
            status="ok",
            call_key=self.call_key,
            input_tokens=3,
            output_tokens=2,
            cost_usd=Decimal("0.000001"),
        )
        return ModelResult(value=cast(ModelT, Output(answer="ok")), record=record)


def request(**changes: Any) -> ModelRequest[Output]:
    values = {
        "operation": "plan",
        "system": "system template",
        "prompt": "bounded prompt",
        "prompt_revision": "prompt-v1",
        "response_format": Output,
        "max_tokens": 128,
        "attempt": 1,
    } | changes
    return ModelRequest(**values)


async def test_success_preserves_the_value_and_usage_but_assigns_the_resume_key() -> None:
    client = FakeClient(call_key="provider-supplied-key")

    result = await execute(client, request())  # type: ignore[arg-type]

    assert result.value == Output(answer="ok")
    assert result.duplicate is False
    assert len(result.record.call_key) == 64
    assert result.record.call_key != "provider-supplied-key"
    assert (result.record.input_tokens, result.record.output_tokens) == (3, 2)
    assert result.record.cost_usd == Decimal("0.000001")


async def test_an_identical_resume_returns_the_previous_record_without_provider_io() -> None:
    first = await execute(FakeClient(), request())  # type: ignore[arg-type]
    client = FakeClient()

    resumed = await execute(client, request(), history=(first.record,))  # type: ignore[arg-type]

    assert resumed.duplicate is True
    assert resumed.value is None
    assert resumed.record == first.record
    assert client.requests == []


@pytest.mark.parametrize(
    "changes",
    [
        {"operation": "review"},
        {"prompt": "different prompt"},
        {"prompt_revision": "prompt-v2"},
        {"attempt": 2},
    ],
)
async def test_changed_request_identity_does_not_reuse_the_previous_attempt(changes: dict[str, Any]) -> None:
    client = FakeClient()
    first = await execute(client, request())  # type: ignore[arg-type]

    second = await execute(client, request(**changes), history=(first.record,))  # type: ignore[arg-type]

    assert second.duplicate is False
    assert second.record.call_key != first.record.call_key
    assert len(client.requests) == 2


async def test_unicode_prompt_content_is_part_of_resume_identity() -> None:
    client = FakeClient()
    first = await execute(client, request(prompt="café 🚀"))  # type: ignore[arg-type]

    same = await execute(client, request(prompt="café 🚀"), history=(first.record,))  # type: ignore[arg-type]
    different = await execute(client, request(prompt="cafe 🚀"), history=(first.record,))  # type: ignore[arg-type]

    assert same.duplicate is True
    assert different.duplicate is False
    assert different.record.call_key != first.record.call_key


async def test_a_provider_exception_becomes_a_safe_record_with_a_resume_key() -> None:
    client = FakeClient(error=RuntimeError("provider secret detail"))

    result = await execute(client, request())  # type: ignore[arg-type]

    assert result.value is None
    assert result.duplicate is False
    assert result.record.status == "error"
    assert result.record.error_code == "model_unavailable"
    assert result.record.model_id == "fake-model"
    assert result.record.model_revision == "fake-revision"
    assert len(result.record.call_key) == 64
    assert "provider secret detail" not in result.record.model_dump_json()
