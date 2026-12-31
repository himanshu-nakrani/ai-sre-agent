"""Model configuration is explicit, pinned, priced, and secret-safe."""

from decimal import Decimal

import pytest
from pydantic import ValidationError

from sre_agent.model.anthropic import AnthropicModelClient
from sre_agent.model.factory import model_map, model_map_for_client, open_model
from sre_agent.settings import Settings

DSN = "postgresql://localhost/sre"


def test_model_is_optional() -> None:
    settings = Settings(database_url=DSN)
    assert settings.model_id is None
    assert open_model(settings) is None
    assert model_map(settings) == {}


@pytest.mark.parametrize(
    "changes",
    [
        {"model_id": "family"},
        {"model_id": "family", "model_revision": "exact-v1"},
        {
            "model_id": "family",
            "model_revision": "exact-v1",
            "model_input_cost_per_million": Decimal(1),
            "model_output_cost_per_million": Decimal(1),
        },
    ],
)
def test_incomplete_model_configuration_is_refused(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(database_url=DSN, **changes)


def test_gateway_factory_preserves_exact_revision_without_calling_the_provider() -> None:
    settings = Settings(
        database_url=DSN,
        model_id="family",
        model_revision="exact-v1",
        model_api_key="test-key",
        model_base_url="https://gateway.internal/private-path",
        model_input_cost_per_million=Decimal("1.5"),
        model_output_cost_per_million=Decimal("6"),
    )
    model = open_model(settings)
    assert isinstance(model, AnthropicModelClient)
    assert model.model_id == "family"
    assert model.model_revision == "exact-v1"
    assert "test-key" not in repr(settings)
    assert "private-path" not in repr(settings)
    identity = model_map(settings)
    assert set(identity) == {"planner", "synthesis", "reviewer"}
    assert len(set(identity.values())) == 1
    assert "private-path" not in identity["planner"]
    assert model_map_for_client(model) == identity
    other_gateway = settings.model_copy(update={"model_base_url": "https://other-gateway.internal/v1"})
    assert model_map(other_gateway) != model_map_for_client(model)


def test_freeze_identity_separates_family_revision_and_gateway() -> None:
    base: dict[str, object] = {
        "database_url": DSN,
        "model_revision": "shared-revision",
        "model_api_key": "test-key",
        "model_input_cost_per_million": Decimal(1),
        "model_output_cost_per_million": Decimal(1),
    }
    first = Settings(**base, model_id="family-a", model_base_url="https://gateway-a.internal/v1")
    other_family = Settings(**base, model_id="family-b", model_base_url="https://gateway-a.internal/v1")
    other_gateway = Settings(**base, model_id="family-a", model_base_url="https://gateway-b.internal/v1")
    other_revision = Settings(
        **{**base, "model_revision": "other-revision"},
        model_id="family-a",
        model_base_url="https://gateway-a.internal/v1",
    )

    identities = [
        model_map(settings)["planner"]
        for settings in (first, other_family, other_gateway, other_revision)
    ]
    assert len(set(identities)) == 4


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://gateway.internal/v1",
        "https://user:fake-url-secret@gateway.internal/v1",
        "https://gateway.internal/v1?token=fake-query-secret",
        "ftp://gateway.internal/v1",
    ],
)
def test_unsafe_gateway_endpoints_are_refused(endpoint: str) -> None:
    with pytest.raises(ValidationError):
        Settings(
            database_url=DSN,
            model_id="family",
            model_revision="exact-v1",
            model_api_key="test-key",
            model_base_url=endpoint,
            model_input_cost_per_million=Decimal(1),
            model_output_cost_per_million=Decimal(1),
        )
