"""One tool call of an investigation: what was asked, why, and what came back."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from sre_agent.domain.observation import Observation, Source

# Hard limits of SPEC §5.3. The schema repeats them, so not even a bug can exceed them.
MAX_CALLS = 8
MAX_ROUNDS = 2

SOURCE_OF: Mapping[str, Source] = MappingProxyType(
    {"metric_window": "metric", "trace_sample": "trace", "search_logs": "log", "list_changes": "change"}
)
TOOL_OF: Mapping[Source, str] = MappingProxyType({source: tool for tool, source in SOURCE_OF.items()})


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tool: str
    args: dict[str, Any]
    reason: str = "default evidence"


Status = Literal["ok", "error", "timeout", "rejected"]


class Outcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    step: Step
    status: Status
    latency_ms: int
    observations: list[Observation] = []
    data_until: int | None = None
    error_code: str | None = None
    message: str | None = None
    retryable: bool = False
    sample: str | None = Field(default=None, repr=False)  # JSON that is too large for the database

    @property
    def source(self) -> Source:
        return SOURCE_OF[self.step.tool]


@dataclass(frozen=True, slots=True)
class Call:
    """A tool call as the audit trail remembers it."""

    tool: str
    round: int
    args: Mapping[str, Any]
    status: Status
    error_code: str | None
    data_until: int | None


@dataclass(frozen=True, slots=True)
class Evidence:
    """Everything one investigation has stored so far. Observations carry their evidence ids."""

    calls: tuple[Call, ...] = ()
    observations: tuple[Observation, ...] = ()
