"""Inventory canonicalization and alias ambiguity contracts."""

from __future__ import annotations

import pytest
from hypothesis import assume, given, seed, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from sre_agent.domain.inventory import Inventory, Service

SHOP = Inventory(
    services=(
        Service(
            name="paymentservice",
            aliases=("payment", "pay"),
            addresses=("paymentservice:50051",),
        ),
        Service(name="frontend", aliases=("web",)),
    )
)


def test_an_empty_inventory_has_no_names_addresses_or_resolutions() -> None:
    inventory = Inventory(services=())
    assert inventory.names == ()
    assert inventory.addresses == {}
    assert len(inventory) == 0
    assert inventory.resolve("anything") is None


@pytest.mark.parametrize("requested", ["paymentservice", " PaymentService ", "PAYMENT", " pay "])
def test_canonical_names_and_aliases_resolve_case_insensitively_with_surrounding_space(
    requested: str,
) -> None:
    assert SHOP.resolve(requested) == "paymentservice"


@pytest.mark.parametrize("requested", ["", "unknown", "paymen"])
def test_unknown_or_blank_names_do_not_resolve(requested: str) -> None:
    assert SHOP.resolve(requested) is None


def test_unicode_aliases_use_the_same_canonicalization() -> None:
    inventory = Inventory(services=(Service(name="service", aliases=("caf\u00e9",)),))
    assert inventory.resolve("  CAF\u00c9  ") == "service"


@pytest.mark.parametrize(
    "services",
    [
        (Service(name="Payment"), Service(name="payment")),
        (Service(name="payment", aliases=("pay",)), Service(name="pay")),
        (Service(name="payment", aliases=("pay",)), Service(name="other", aliases=("PAY",))),
    ],
)
def test_names_and_aliases_cannot_ambiguously_identify_multiple_services(
    services: tuple[Service, ...],
) -> None:
    with pytest.raises(ValueError, match="names more than one service"):
        Inventory(services=services)


def test_repeating_an_alias_within_one_service_is_not_cross_service_ambiguity() -> None:
    inventory = Inventory(services=(Service(name="payment", aliases=("pay", "PAY")),))
    assert inventory.resolve("pay") == "payment"


def test_metadata_exposes_canonical_names_addresses_and_membership() -> None:
    assert SHOP.names == ("paymentservice", "frontend")
    assert SHOP.addresses == {"paymentservice": ("paymentservice:50051",), "frontend": ()}
    assert len(SHOP) == 2
    assert "paymentservice" in SHOP
    assert "unknown" not in SHOP


def test_inventory_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError) as refused:
        Inventory(services=(), unexpected=True)
    assert refused.value.errors()[0]["type"] == "extra_forbidden"


def test_inventory_is_frozen() -> None:
    with pytest.raises(ValidationError, match="frozen"):
        SHOP.services = ()


@settings(max_examples=10)
@given(
    name=st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=12),
    alias=st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=12),
)
@seed(20261231)
def test_every_generated_canonical_name_and_alias_resolves_to_its_own_service(name: str, alias: str) -> None:
    assume(name != alias)
    inventory = Inventory(services=(Service(name=name, aliases=(alias,)),))
    assert inventory.resolve(name) == name
    assert inventory.resolve(alias) == name
    assert inventory.resolve(f"  {alias.upper()}  ") == name
