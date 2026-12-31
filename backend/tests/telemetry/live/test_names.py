from __future__ import annotations

import re

import pytest

from sre_agent.domain.inventory import Inventory
from sre_agent.telemetry.live.names import MENTIONS_SWITCH, Names
from tests.telemetry.live.sources import SHOP


def test_only_services_of_the_inventory_have_a_name() -> None:
    names = Names(SHOP)
    assert names.resolve("Checkout") == "checkout"
    assert names.resolve("oteldemo.PaymentService") == "payment"
    assert names.resolve("kafka") is None
    assert names.resolve(None) is None
    assert names.resolve("") is None


def test_an_address_names_the_service_that_is_expected_there() -> None:
    names = Names(SHOP)
    assert names.reached_at("payment:50051") == "payment"
    assert names.reached_at("payment:9999") is None
    assert names.reached_at(None) is None


def test_the_fault_switches_have_no_name_even_when_the_inventory_lists_them() -> None:
    names = Names(
        Inventory.model_validate(
            {
                "services": [
                    {"name": "flagd", "addresses": ["flagd:8013"]},
                    {"name": "flags", "aliases": ["flagd-ui"], "addresses": ["flagd-ui:4000"]},
                ]
            }
        )
    )
    assert names.resolve("flagd") is None
    assert names.resolve("Flagd-UI") is None
    assert names.reached_at("flagd:8013") is None


@pytest.mark.parametrize(
    "text",
    [
        "Error: Product Catalog Fail Feature Flag Enabled",
        "feature_flag.evaluation",
        "featureflag",
        "flagservice",
        "resolve boolean flag via flagd.evaluation.v1.Service",
        "OpenFeature hook",
        "POST /ofrep/v1/evaluate/flags/paymentFailure",
    ],
)
def test_text_about_the_switches_is_recognised(text: str) -> None:
    assert re.search(MENTIONS_SWITCH, text)


@pytest.mark.parametrize("text", ["Charge request received.", "flagged for review", "new feature: gift wrap"])
def test_ordinary_text_is_not(text: str) -> None:
    assert not re.search(MENTIONS_SWITCH, text)
