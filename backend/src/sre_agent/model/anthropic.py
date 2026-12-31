"""Anthropic structured-output calls with durable, minimal call provenance."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal

import httpx
import httpx2
from anthropic import (
    APIConnectionError,
    APIError,
    APIResponseValidationError,
    APIStatusError,
    APITimeoutError,
    AsyncAnthropic,
)
from pydantic import BaseModel, ValidationError

from sre_agent.domain.model_call import CallStatus, ModelCallRecord
from sre_agent.model.types import ModelRequest, ModelResult
from sre_agent.settings import validate_gateway_url

_MILLION = Decimal(1_000_000)
_COST_QUANTUM = Decimal("0.000001")


class AnthropicModelClient:
    """One pinned Anthropic model, called through the typed Messages API."""

    def __init__(
        self,
        model_id: str,
        model_revision: str,
        input_cost_per_million: Decimal,
        output_cost_per_million: Decimal,
        timeout_seconds: float = 60.0,
        api_key: str | None = None,
        base_url: str | None = None,
        client: AsyncAnthropic | None = None,
    ) -> None:
        self._model_id = model_id
        self._model_revision = model_revision
        self._gateway_identity = validate_gateway_url(base_url) or "https://api.anthropic.com"
        self._input_cost_per_million = input_cost_per_million
        self._output_cost_per_million = output_cost_per_million
        self._timeout_seconds = timeout_seconds
        self._client = (
            client
            if client is not None
            else AsyncAnthropic(api_key=api_key, base_url=base_url, timeout=timeout_seconds)
        )

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def model_revision(self) -> str:
        return self._model_revision

    @property
    def gateway_identity(self) -> str:
        return self._gateway_identity

    async def complete[ModelT: BaseModel](self, request: ModelRequest[ModelT]) -> ModelResult[ModelT]:
        input_tokens = 0
        output_tokens = 0
        served_model: str | None = None
        try:
            response = await self._client.messages.parse(
                system=request.system,
                messages=[{"role": "user", "content": request.prompt}],
                max_tokens=request.max_tokens,
                model=self._model_revision,
                output_format=request.response_format,
                timeout=self._timeout_seconds,
            )
            input_tokens = response.usage.input_tokens
            output_tokens = response.usage.output_tokens
            served_model = str(response.model)
            value = response.parsed_output
        except ValidationError:
            return self._result(
                request, None, "error", "validation_error", input_tokens, output_tokens, served_model
            )
        except APIError as exc:
            usage = _body_usage(exc.body)
            if usage is not None:
                input_tokens, output_tokens = usage
            return self._result(
                request,
                None,
                "error",
                _api_error_code(exc),
                input_tokens,
                output_tokens,
            )
        except (httpx.TimeoutException, httpx2.TimeoutException):
            return self._result(request, None, "error", "timeout", input_tokens, output_tokens)
        except (httpx.HTTPError, httpx2.HTTPError):
            return self._result(request, None, "error", "http_error", input_tokens, output_tokens)

        if served_model != self._model_revision:
            return self._result(
                request,
                None,
                "error",
                "model_revision_mismatch",
                input_tokens,
                output_tokens,
                served_model,
            )
        status: CallStatus = "ok" if value is not None else "invalid"
        error_code = None if value is not None else "invalid_output"
        return self._result(request, value, status, error_code, input_tokens, output_tokens, served_model)

    def _result[ModelT: BaseModel](
        self,
        request: ModelRequest[ModelT],
        value: ModelT | None,
        status: CallStatus,
        error_code: str | None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        served_model: str | None = None,
    ) -> ModelResult[ModelT]:
        cost = (
            Decimal(input_tokens) * self._input_cost_per_million
            + Decimal(output_tokens) * self._output_cost_per_million
        ) / _MILLION
        return ModelResult(
            value=value,
            record=ModelCallRecord(
                operation=request.operation,
                model_id=self._model_id,
                model_revision=self._model_revision,
                served_model=served_model,
                prompt_revision=request.prompt_revision,
                status=status,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_usd=cost.quantize(_COST_QUANTUM),
                error_code=error_code,
            ),
        )


def _api_error_code(error: APIError) -> str:
    """Map SDK failures to stable codes without persisting provider-controlled text."""
    if isinstance(error, APITimeoutError):
        return "timeout"
    if isinstance(error, APIResponseValidationError):
        return "response_validation"
    if isinstance(error, APIStatusError):
        if error.status_code == 429:
            return "rate_limited"
        if error.status_code >= 500:
            return "server_error"
        return "http_error"
    if isinstance(error, APIConnectionError):
        return "connection_error"
    return "api_error"


def _body_usage(body: object) -> tuple[int, int] | None:
    """Recover aggregate billing usage when response validation supplied the body."""
    if not isinstance(body, Mapping):
        return None
    usage = body.get("usage")
    if not isinstance(usage, Mapping):
        return None
    input_tokens = _token_count(usage.get("input_tokens"))
    output_tokens = _token_count(usage.get("output_tokens"))
    if input_tokens is None or output_tokens is None:
        return None
    return input_tokens, output_tokens


def _token_count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value
