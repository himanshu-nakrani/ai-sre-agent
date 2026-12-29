"""Everything a deployment may change. Read from ``SRE_*`` environment variables."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SRE_", extra="ignore", frozen=True)

    database_url: str = Field(repr=False)  # may hold a password, so it never appears in a log line
    db_connections: int = Field(default=10, ge=2, le=100)

    # Intake
    alerts_per_minute: int = Field(default=60, ge=1, description="Per credential; more answers 429.")
    max_waiting_jobs: int = Field(default=200, ge=1, description="A longer queue answers 503.")

    # Worker
    concurrency: int = Field(default=5, ge=1, le=20)
    poll_seconds: float = Field(default=1.0, gt=0, le=30)
    lease_seconds: float = Field(default=30.0, ge=1, le=600)
    max_attempts: int = Field(default=5, ge=1, le=20)
    wall_budget_seconds: float = Field(default=75.0, gt=0, le=600)
    tool_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
