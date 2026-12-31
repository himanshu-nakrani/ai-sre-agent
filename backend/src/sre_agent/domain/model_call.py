"""Domain-owned provenance for one structured model attempt."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Operation = Literal["plan", "synthesis", "review"]
CallStatus = Literal["ok", "invalid", "error"]


class ModelCallRecord(BaseModel):
    """One model attempt. No prompts, credentials, or raw telemetry are stored here."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    operation: Operation
    model_id: str
    model_revision: str
    prompt_revision: str
    status: CallStatus
    call_key: str = ""
    served_model: str | None = None
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cost_usd: Decimal = Field(default=Decimal(0), ge=0)
    error_code: str | None = None
    invalid_citation_ids: tuple[str, ...] = Field(default=(), max_length=320)
