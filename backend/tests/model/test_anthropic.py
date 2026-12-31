"""Contract tests for the Anthropic adapter; all SDK interactions are fakes."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import httpx
import httpx2
import pytest
from anthropic import (
    APIResponseValidationError,
    APIStatusError,
    APITimeoutError,
    AsyncAnthropic,
)
from pydantic import BaseModel, ValidationError

import sre_agent.model.anthropic as anthropic_module
from sre_agent.model.anthropic import AnthropicModelClient
from sre_agent.model.types import ModelRequest

INPUT_RATE = Decimal("3.25")
OUTPUT_RATE = Decimal("15.75")
REVISION = "claude-sonnet-4-5-20260918"


class Output(BaseModel):
    answer: str
    confidence: int


def request() -> ModelRequest[Output]:
    return ModelRequest(
        operation="plan",
        system="system instructions",
        prompt="prompt that must not be recorded",
        prompt_revision="prompt-v7",
        response_format=Output,
        max_tokens=777,
    )


def response(
    parsed: Output | None, input_tokens: int, output_tokens: int, served_model: str = REVISION
) -> SimpleNamespace:
    return SimpleNamespace(
        parsed_output=parsed,
        model=served_model,
        usage=SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens),
    )


def client_for(parse: AsyncMock, **kwargs: object) -> AnthropicModelClient:
    sdk = cast(AsyncAnthropic, SimpleNamespace(messages=SimpleNamespace(parse=parse)))
    return AnthropicModelClient(
        model_id="claude-sonnet-4-5",
        model_revision=REVISION,
        input_cost_per_million=INPUT_RATE,
        output_cost_per_million=OUTPUT_RATE,
        timeout_seconds=12.5,
        client=sdk,
        **kwargs,
    )


async def test_typed_success_uses_the_exact_revision_and_bounded_request() -> None:
    parsed = Output(answer="check the deploy", confidence=9)
    parse = AsyncMock(return_value=response(parsed, input_tokens=100, output_tokens=20))
    client = client_for(parse)

    result = await client.complete(request())

    assert result.value == parsed
    assert result.record.operation == "plan"
    assert result.record.model_id == "claude-sonnet-4-5"
    assert result.record.model_revision == REVISION
    assert result.record.served_model == REVISION
    assert result.record.prompt_revision == "prompt-v7"
    assert result.record.status == "ok"
    assert result.record.error_code is None
    assert (result.record.input_tokens, result.record.output_tokens) == (100, 20)
    assert result.record.cost_usd == Decimal("0.000640")
    assert (client.model_id, client.model_revision) == ("claude-sonnet-4-5", REVISION)
    assert client.gateway_identity == "https://api.anthropic.com"
    parse.assert_awaited_once_with(
        system="system instructions",
        messages=[{"role": "user", "content": "prompt that must not be recorded"}],
        max_tokens=777,
        model=REVISION,
        output_format=Output,
        timeout=12.5,
    )


async def test_direct_adapter_also_rejects_an_insecure_gateway() -> None:
    with pytest.raises(ValueError, match="https"):
        client_for(AsyncMock(), base_url="http://gateway.internal/v1")


async def test_served_revision_mismatch_is_rejected_and_recorded() -> None:
    parsed = Output(answer="wrong revision", confidence=1)
    parse = AsyncMock(
        return_value=response(parsed, input_tokens=10, output_tokens=5, served_model="actual-other-revision")
    )

    result = await client_for(parse).complete(request())

    assert result.value is None
    assert result.record.status == "error"
    assert result.record.error_code == "model_revision_mismatch"
    assert result.record.model_revision == REVISION
    assert result.record.served_model == "actual-other-revision"


async def test_missing_parsed_output_is_invalid_but_keeps_usage_and_cost() -> None:
    parse = AsyncMock(return_value=response(None, input_tokens=1_234, output_tokens=567))

    result = await client_for(parse).complete(request())

    assert result.value is None
    assert result.record.status == "invalid"
    assert result.record.error_code == "invalid_output"
    assert (result.record.input_tokens, result.record.output_tokens) == (1_234, 567)
    assert result.record.cost_usd == Decimal("0.012941")


async def test_output_validation_failure_is_a_safe_error_result() -> None:
    try:
        Output.model_validate({"confidence": 4})
    except ValidationError as exc:
        parse = AsyncMock(side_effect=exc)
    else:
        raise AssertionError("the fake output should be invalid")

    result = await client_for(parse).complete(request())

    assert result.value is None
    assert result.record.status == "error"
    assert result.record.error_code == "validation_error"
    assert result.record.cost_usd == Decimal("0.000000")
    assert "Field required" not in result.record.model_dump_json()


@pytest.mark.parametrize(
    ("input_tokens", "output_tokens", "expected"),
    [
        (1_000, 0, Decimal("0.003250")),
        (0, 1_000, Decimal("0.015750")),
        (1_234, 567, Decimal("0.012941")),
    ],
)
async def test_cost_uses_each_configured_rate_and_six_decimal_places(
    input_tokens: int, output_tokens: int, expected: Decimal
) -> None:
    parsed = Output(answer="ok", confidence=10)
    parse = AsyncMock(return_value=response(parsed, input_tokens, output_tokens))

    result = await client_for(parse).complete(request())

    assert result.record.cost_usd == expected
    assert result.record.cost_usd.as_tuple().exponent == -6


async def test_sdk_timeout_is_a_safe_error_result() -> None:
    http_request = httpx2.Request("POST", "https://gateway.invalid/v1/messages")
    parse = AsyncMock(side_effect=APITimeoutError(http_request, message="sensitive timeout detail"))

    result = await client_for(parse).complete(request())

    assert result.value is None
    assert result.record.status == "error"
    assert result.record.error_code == "timeout"
    assert (result.record.input_tokens, result.record.output_tokens) == (0, 0)
    assert result.record.cost_usd == Decimal("0.000000")
    assert "sensitive timeout detail" not in result.record.model_dump_json()


async def test_api_error_does_not_leak_credentials_prompts_or_provider_details() -> None:
    http_request = httpx2.Request("POST", "https://gateway.invalid/v1/messages")
    body = {"error": {"message": "provider secret detail"}}
    http_response = httpx2.Response(500, request=http_request, json=body)
    parse = AsyncMock(
        side_effect=APIStatusError("provider secret detail", response=http_response, body=body)
    )
    client = client_for(parse, api_key="credential that must stay secret")

    result = await client.complete(request())

    assert result.record.status == "error"
    assert result.record.error_code == "server_error"
    recorded = result.record.model_dump_json()
    for sensitive in (
        "credential that must stay secret",
        "prompt that must not be recorded",
        "provider secret detail",
        "gateway.invalid",
    ):
        assert sensitive not in recorded


async def test_response_validation_error_recovers_usage_from_the_response_body() -> None:
    http_request = httpx2.Request("POST", "https://gateway.invalid/v1/messages")
    body = {
        "usage": {"input_tokens": 1_234, "output_tokens": 567},
        "content": "raw response that must not be recorded",
    }
    http_response = httpx2.Response(200, request=http_request, json=body)
    parse = AsyncMock(side_effect=APIResponseValidationError(http_response, body))

    result = await client_for(parse).complete(request())

    assert result.value is None
    assert result.record.status == "error"
    assert result.record.error_code == "response_validation"
    assert (result.record.input_tokens, result.record.output_tokens) == (1_234, 567)
    assert result.record.cost_usd == Decimal("0.012941")
    assert "raw response that must not be recorded" not in result.record.model_dump_json()


@pytest.mark.parametrize("error", [httpx.HTTPError("http failure"), httpx2.HTTPError("http failure")])
async def test_direct_http_failures_are_contained(error: Exception) -> None:
    parse = AsyncMock(side_effect=error)

    result = await client_for(parse).complete(request())

    assert result.value is None
    assert result.record.status == "error"
    assert result.record.error_code == "http_error"


def test_gateway_auth_base_url_and_timeout_are_forwarded_to_the_sdk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    sdk = SimpleNamespace(messages=SimpleNamespace(parse=AsyncMock()))

    def fake_sdk(**kwargs: object) -> object:
        captured.update(kwargs)
        return sdk

    monkeypatch.setattr(anthropic_module, "AsyncAnthropic", fake_sdk)

    client = AnthropicModelClient(
        model_id="gateway-family",
        model_revision=REVISION,
        input_cost_per_million=INPUT_RATE,
        output_cost_per_million=OUTPUT_RATE,
        timeout_seconds=9.5,
        api_key="not-a-real-credential",
        base_url="https://llm-gateway.invalid",
    )

    assert captured == {
        "api_key": "not-a-real-credential",
        "base_url": "https://llm-gateway.invalid",
        "timeout": 9.5,
    }
    assert (client.model_id, client.model_revision) == ("gateway-family", REVISION)
