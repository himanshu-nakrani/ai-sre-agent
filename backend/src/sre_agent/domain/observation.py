"""One citable claim about one service, with the numbers that back it."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Source = Literal["metric", "trace", "log", "change"]
ObservationVerdict = Literal["deviating", "healthy", "insufficient", "context"]

# Signals by what they can say about a service. Anything not listed here is context and never scores.
RESOURCE = frozenset({"cpu", "memory", "disk_io", "sockets"})  # its own saturation
SYMPTOM = frozenset({"latency", "error_rate"})  # may be its own fault or passed on by something it calls
OWN_WORK = frozenset({"own_errors", "own_latency"})  # failures inside the service, seen in spans
CALL = frozenset({"call_errors", "call_latency", "address_mismatch"})  # failures on one caller-to-callee edge
OWN_LOGS = frozenset({"error_logs"})


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: Source
    source_event_id: str  # the same question always gets the same id, so a resumed run cannot duplicate it
    service: str | None  # the callee, for a call edge
    peer: str | None = None  # the caller, for a call edge
    signal: str
    verdict: ObservationVerdict
    window_start: int
    window_end: int
    first: int | None = None  # start of the first abnormal bucket, or when a change happened
    last: int | None = None
    summary: str
    sample_size: int
    partial: bool = False
    data: dict[str, Any] = Field(default_factory=dict)

    evidence_id: str | None = None  # assigned when stored
    payload_ref: str | None = None
    redacted: bool = False

    def __hash__(self) -> int:
        return hash((self.source, self.source_event_id))
