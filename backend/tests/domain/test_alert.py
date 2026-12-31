"""Alert window and schema boundaries at the domain boundary."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from sre_agent.domain.alert import Alert
from sre_agent.domain.windows import WindowSpec

ONSET = 1_768_443_600


def make_alert(**changes: Any) -> Alert:
    values = {
        "fingerprint": "checkout-errors",
        "service": "checkout",
        "onset": ONSET,
        "severity": "high",
    } | changes
    return Alert(**values)


def test_the_default_window_is_ten_one_minute_incident_buckets() -> None:
    assert make_alert().window == WindowSpec(onset=ONSET, incident=10)


@pytest.mark.parametrize(("seconds", "buckets"), [(300, 5), (301, 6), (600, 10), (3599, 60), (3600, 60)])
def test_window_duration_rounds_up_to_whole_buckets(seconds: int, buckets: int) -> None:
    assert make_alert(window_seconds=seconds).window == WindowSpec(onset=ONSET, incident=buckets)


@pytest.mark.parametrize("seconds", [-1, 0, 299, 3601])
def test_window_duration_outside_the_registered_bounds_is_rejected(seconds: int) -> None:
    with pytest.raises(ValidationError):
        make_alert(window_seconds=seconds)


def test_an_optional_route_may_be_null() -> None:
    assert make_alert().affected_route is None


def test_unicode_route_text_is_preserved_at_the_domain_boundary() -> None:
    route = "POST /caf\u00e9/\U0001f680"
    assert make_alert(affected_route=route).affected_route == route


def test_alert_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError) as refused:
        make_alert(unexpected="value")
    assert refused.value.errors()[0]["type"] == "extra_forbidden"


def test_alert_is_frozen() -> None:
    alert = make_alert()
    with pytest.raises(ValidationError, match="frozen"):
        alert.onset = ONSET + 1
