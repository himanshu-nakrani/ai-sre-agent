"""What an investigation says at the end (SPEC §7.4). The rules here hold however the text was written."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from sre_agent.domain.model_call import ModelCallRecord
from sre_agent.domain.observation import Source
from sre_agent.domain.ranking import FailureMode

ReportState = Literal["complete", "partial", "insufficient_evidence"]
Band = Literal["low", "medium", "high"]
CutShort = Literal["time_budget", "model_unavailable", "repeated_failures"]


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FaultInterval(_Frozen):
    start: datetime | None = None
    end: datetime | None = None  # None while the fault is still going on


class NextCheck(_Frozen):
    """The one query that would most reduce the uncertainty, ready to run."""

    tool: str
    service: str | None
    query: str  # what to look for, in words
    args: dict[str, Any]


class Hypothesis(_Frozen):
    rank: int
    service: str
    statement: str
    confidence_band: Band
    fault_interval: FaultInterval
    evidence_ids: tuple[str, ...] = Field(min_length=1)
    counter_evidence_ids: tuple[str, ...]
    alternative_or_missing_check: str


class ScoredService(_Frozen):
    """One line of the ranking, term by term, so a reader can check the arithmetic."""

    service: str
    score: float
    earliness: float
    path_coverage: float
    corroboration: float
    counter_evidence: float
    first: datetime | None
    failure_mode: FailureMode
    propagated_from: str | None
    sources: tuple[Source, ...]


class ToolFailure(_Frozen):
    tool: str
    code: str


class Provenance(_Frozen):
    """SRE-07 AC2: what it took to write this report."""

    wall_time_ms: int
    tool_failures: tuple[ToolFailure, ...] = ()
    model_id: str | None = None  # None when no model took part
    model_revision: str | None = None
    served_model: str | None = None
    prompt_revision: str | None = None
    token_usage: dict[str, int] = Field(default_factory=lambda: {"input": 0, "output": 0})
    cost_usd: Decimal = Decimal(0)
    model_calls: tuple[ModelCallRecord, ...] = ()


class Report(_Frozen):
    state: ReportState
    suspected_service: str | None
    failure_mode: FailureMode | None
    hypothesis: str
    fault_interval: FaultInterval
    evidence_ids: tuple[str, ...]
    counter_evidence_ids: tuple[str, ...]
    alternatives: tuple[str, ...]
    next_check: NextCheck | None
    failed_sources: tuple[str, ...]  # tool names
    cut_short: CutShort | None = None
    warnings: tuple[str, ...] = ()
    data_as_of: datetime | None = None
    hypotheses: tuple[Hypothesis, ...] = ()
    candidates: tuple[ScoredService, ...] = ()
    provenance: Provenance

    @model_validator(mode="after")
    def _says_only_what_it_may(self) -> Self:
        if self.state == "insufficient_evidence":
            if self.suspected_service is not None or self.hypotheses:
                raise ValueError("an abstention may not name a suspect")
            if self.next_check is None:
                raise ValueError("an abstention must say what to check next")
        elif self.suspected_service is None or not self.evidence_ids:
            raise ValueError("a diagnosis needs a service and evidence")
        elif not self.alternatives and self.next_check is None:
            raise ValueError("a diagnosis needs an alternative or a missing check")
        if (self.state == "partial") != (
            self.cut_short is not None
        ) and self.state != "insufficient_evidence":
            raise ValueError("partial means the investigation was cut short, and the reason is given")
        return self
