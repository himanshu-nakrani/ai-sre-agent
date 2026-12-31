"""Typed model requests, results, and the provider protocol."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from pydantic import BaseModel

from sre_agent.domain.model_call import ModelCallRecord as _ModelCallRecord
from sre_agent.domain.model_call import Operation as _Operation


@dataclass(frozen=True, slots=True)
class ModelRequest[ModelT: BaseModel]:
    """A bounded structured-output request."""

    operation: _Operation
    system: str
    prompt: str
    prompt_revision: str
    response_format: type[ModelT]
    max_tokens: int = 2_048
    attempt: int = 1


@dataclass(frozen=True, slots=True)
class ModelResult[ModelT: BaseModel]:
    """A parsed value when valid, plus usage even when parsing or the call failed."""

    value: ModelT | None
    record: _ModelCallRecord
    duplicate: bool = False


class ModelClient(Protocol):
    """The single entry point for every planner, synthesis, and reviewer call."""

    @property
    def model_id(self) -> str: ...

    @property
    def model_revision(self) -> str: ...

    @property
    def gateway_identity(self) -> str: ...

    async def complete[ModelT: BaseModel](self, request: ModelRequest[ModelT]) -> ModelResult[ModelT]:
        """Return a result rather than raising for expected SDK or validation failures."""
        ...
