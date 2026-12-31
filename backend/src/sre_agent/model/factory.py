"""Build the single configured model entry point, or retain the deterministic fallback."""

from __future__ import annotations

import hashlib
import json
from urllib.parse import urlsplit

from sre_agent.model.anthropic import AnthropicModelClient
from sre_agent.model.types import ModelClient
from sre_agent.settings import ModelSettings


def model_map(settings: ModelSettings) -> dict[str, str]:
    """Identical roles share one pinned family/revision/gateway identity for freeze records."""
    if settings.model_id is None:
        return {}
    assert settings.model_revision is not None
    return _model_map(settings.model_id, settings.model_revision, settings.model_base_url)


def model_map_for_client(client: ModelClient) -> dict[str, str]:
    """Return the identity of the actual opened client for comparison with freeze settings."""
    return _model_map(client.model_id, client.model_revision, client.gateway_identity)


def _model_map(model_id: str, model_revision: str, endpoint: str | None) -> dict[str, str]:
    endpoint = endpoint or "https://api.anthropic.com"
    url = urlsplit(endpoint)
    identity = json.dumps(
        [
            model_id,
            model_revision,
            f"{url.scheme}://{url.netloc}",
            hashlib.sha256(endpoint.encode()).hexdigest()[:12],
        ],
        separators=(",", ":"),
    )
    return dict.fromkeys(("planner", "synthesis", "reviewer"), identity)


def open_model(settings: ModelSettings) -> ModelClient | None:
    if settings.model_id is None:
        return None
    assert settings.model_revision is not None  # Settings validates the complete model configuration.
    api_key = settings.model_api_key.get_secret_value() if settings.model_api_key else None
    return AnthropicModelClient(
        model_id=settings.model_id,
        model_revision=settings.model_revision,
        api_key=api_key,
        base_url=settings.model_base_url,
        input_cost_per_million=settings.model_input_cost_per_million,
        output_cost_per_million=settings.model_output_cost_per_million,
        timeout_seconds=settings.model_timeout_seconds,
    )
