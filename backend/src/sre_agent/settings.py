"""Deployment settings read from ``SRE_*`` environment variables."""

from __future__ import annotations

from decimal import Decimal
from urllib.parse import urlsplit

import psycopg
from psycopg.conninfo import conninfo_to_dict
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def validate_gateway_url(endpoint: str | None) -> str | None:
    if endpoint is None:
        return None
    url = urlsplit(endpoint)
    local = url.hostname in ("localhost", "127.0.0.1", "::1")
    if url.scheme not in ("http", "https") or not url.netloc:
        raise ValueError("expected an http(s) model gateway URL")
    if url.scheme == "http" and not local:
        raise ValueError("remote model gateways require https")
    if url.username or url.password or url.query or url.fragment:
        raise ValueError("model gateway URLs must not contain credentials, queries, or fragments")
    return endpoint


class ModelSettings(BaseSettings):
    """Provider configuration shared by workers and standalone model evaluation."""

    model_config = SettingsConfigDict(
        env_prefix="SRE_", extra="ignore", frozen=True, hide_input_in_errors=True
    )

    # Without model_id, investigations retain the deterministic fallback.
    model_id: str | None = Field(default=None, min_length=1)
    model_revision: str | None = Field(default=None, min_length=1)
    model_api_key: SecretStr | None = Field(default=None, repr=False)
    model_base_url: str | None = Field(default=None, repr=False)
    model_timeout_seconds: float = Field(default=20.0, gt=0, le=120)
    model_input_cost_per_million: Decimal = Field(default=Decimal(0), ge=0)
    model_output_cost_per_million: Decimal = Field(default=Decimal(0), ge=0)

    @model_validator(mode="after")
    def _model_is_pinned_and_priced(self) -> ModelSettings:
        if self.model_id is None:
            return self
        if self.model_revision is None:
            raise ValueError("model_revision must pin the exact model used for API calls")
        if self.model_input_cost_per_million <= 0 or self.model_output_cost_per_million <= 0:
            raise ValueError("model input and output prices must be positive when a model is configured")
        if self.model_api_key is None:
            raise ValueError("model_api_key is required for direct or gateway model access")
        return self

    @field_validator("model_base_url")
    @classmethod
    def _is_an_http_endpoint(cls, endpoint: str | None) -> str | None:
        return validate_gateway_url(endpoint)


class Settings(ModelSettings):
    """API and worker configuration; a database is not needed for standalone model evaluation."""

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
