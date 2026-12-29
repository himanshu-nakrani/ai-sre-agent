"""Everything a deployment may change. Read from ``SRE_*`` environment variables."""

from __future__ import annotations

from urllib.parse import urlsplit

import psycopg
from psycopg.conninfo import conninfo_to_dict
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SRE_", extra="ignore", frozen=True, hide_input_in_errors=True
    )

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

    # Trace samples
    samples: str | None = Field(default=None, description="Where to keep them. Without it, none are kept.")
    sample_days: int = Field(default=7, ge=1, le=365, description="A lifecycle rule in S3 should agree.")

    @field_validator("database_url")
    @classmethod
    def _is_a_connection_string(cls, url: str) -> str:
        try:
            conninfo_to_dict(url)
        except psycopg.ProgrammingError:  # its message quotes the part it could not read
            raise ValueError("this is not a Postgres connection string") from None
        return url

    @field_validator("samples")
    @classmethod
    def _is_a_place(cls, place: str | None) -> str | None:
        if place is not None:
            url = urlsplit(place)
            folder = url.scheme == "file" and not url.netloc and url.path.strip("/")
            bucket = url.scheme == "s3" and url.netloc
            if url.query or url.fragment or not (folder or bucket):
                raise ValueError("expected file:///folder or s3://bucket/prefix")
        return place
