"""What an alert tells the investigation. It says something is wrong, not what."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from sre_agent.domain.windows import WindowSpec

Severity = Literal["critical", "high", "medium", "low"]
SEVERITIES: tuple[Severity, ...] = ("critical", "high", "medium", "low")


class Alert(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    fingerprint: str
    service: str
    onset: int  # epoch seconds
    severity: Severity
    affected_route: str | None = None
    window_seconds: int = Field(default=600, ge=300, le=3600)

    @property
    def window(self) -> WindowSpec:
        """The bucket grid every source is compared on."""
        spec = WindowSpec(onset=self.onset)
        return WindowSpec(onset=self.onset, incident=-(-self.window_seconds // spec.step))
