"""The shapes of the HTTP API (SPEC §7)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from sre_agent.api.auth import Permission
from sre_agent.db.reviews import Outcome as ReviewOutcome
from sre_agent.db.tenants import Role
from sre_agent.domain.alert import Severity
from sre_agent.domain.observation import ObservationVerdict, Source
from sre_agent.domain.report import Report

State = Literal["queued", "running", "waiting", "succeeded", "failed", "cancelled"]

_PRINTABLE = r"^[^\x00-\x1f\x7f]+$"
Name = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100, pattern=_PRINTABLE)
]
Line = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200, pattern=_PRINTABLE)
]
Note = Annotated[str, StringConstraints(pattern=r"^[^\x00]*$")]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AlertIn(_In):
    environment: Name
    fingerprint: Line
    service: Name
    onset: AwareDatetime
    window_seconds: int = Field(default=600, ge=300, le=3600)
    severity: Severity
    affected_route: Line | None = None


class AlertAccepted(BaseModel):
    incident_id: UUID
    state: State
    correlated: bool
    alert_count: int


class IncidentState(BaseModel):
    incident_id: UUID
    state: State


class Me(BaseModel):
    tenant: str
    actor: str
    role: Role
    permissions: list[Permission]


class EnvironmentOut(BaseModel):
    name: str
    services: list[str]
    aliases: dict[str, list[str]]


class Environments(BaseModel):
    environments: list[EnvironmentOut]


class IncidentSummary(BaseModel):
    incident_id: UUID
    environment: str
    telemetry_adapter: str
    fingerprint: str
    service_hint: str
    affected_route: str | None
    severity: Severity
    state: State
    onset_at: datetime
    first_abnormal_at: datetime | None
    first_seen_at: datetime
    last_seen_at: datetime
    alert_count: int
    suspected_service: str | None
    report_state: Literal["complete", "partial", "insufficient_evidence"] | None


class IncidentList(BaseModel):
    incidents: list[IncidentSummary]
    total: int  # how many match, however many are shown


class _ReviewFields(_In):
    outcome: ReviewOutcome
    final_service_label: Name | None = None
    handover_note: Note | None = None


class ReviewIn(_ReviewFields):
    report_revision: int = Field(ge=1)


class ReviewEdit(_ReviewFields):
    pass


class ReviewOut(BaseModel):
    review_id: UUID
    incident_id: UUID
    report_revision: int
    reviewer_id: str
    outcome: ReviewOutcome
    final_service_label: str | None
    handover_note: str | None
    created_at: datetime
    updated_at: datetime


class ReviewList(BaseModel):
    reviews: list[ReviewOut]


class ChangeOut(BaseModel):
    service: str | None
    kind: str
    at: datetime
    summary: str
    evidence_id: str


class ObservationOut(BaseModel):
    evidence_id: str
    source: Source
    service: str | None
    peer: str | None
    signal: str
    verdict: ObservationVerdict
    summary: str
    observed_at: datetime
    sample_size: int
    partial: bool
    redacted: bool


class SampleOut(BaseModel):
    """The traces an observation was computed from. They expire; the observation does not."""

    state: Literal["available", "expired", "unavailable"]
    delivery: Literal["api", "direct"] = "api"
    url: str | None = Field(
        default=None, description="Absolute, or relative to this API. Needs no credential."
    )
    url_expires_at: datetime | None = None


class ObservationDetail(ObservationOut):
    window_start: datetime
    window_end: datetime
    first_at: datetime | None
    last_at: datetime | None
    data: dict[str, Any]
    sample: SampleOut | None


class ToolCallOut(BaseModel):
    seq: int
    round: int
    tool: str
    reason: str
    status: Literal["ok", "error", "timeout", "rejected"]
    latency_ms: int
    error_code: str | None
    message: str | None
    args: dict[str, Any]
    at: datetime


class ReportOut(Report):
    incident_id: UUID
    revision: int
    created_at: datetime
    action_permitted: Literal[False] = False  # v1 has nothing that could act


class IncidentDetail(IncidentSummary):
    window_seconds: int
    event_sequence: int  # changes whenever anything about the incident does
    recent_changes: list[ChangeOut]
    report: ReportOut | None
    report_revisions: list[int]
    observations: list[ObservationOut]
    tool_calls: list[ToolCallOut]


class EventOut(BaseModel):
    id: UUID
    schema_revision: int
    sequence: int
    type: str
    actor: str
    trace_id: str
    payload: dict[str, Any]
    created_at: datetime


class Events(BaseModel):
    events: list[EventOut]
