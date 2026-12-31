"""The dev/locked split is a registered artefact: these tests pin it so it cannot drift silently."""

from collections import Counter

import pytest

from sre_agent.evals import split


def test_enumerates_exactly_the_ninety_labelled_cases():
    refs = split.all_cases()
    assert len(refs) == 90
    assert len({r.case_id for r in refs}) == 90
    assert Counter(r.service for r in refs) == dict.fromkeys(split.SERVICES, 18)


def test_split_is_thirty_dev_and_sixty_locked():
    assert len(split.cases("dev")) == 30
    assert len(split.cases("locked")) == 60


def test_repeats_of_a_group_never_straddle_the_split():
    dev = {(r.service, r.fault) for r in split.cases("dev")}
    locked = {(r.service, r.fault) for r in split.cases("locked")}
    assert dev.isdisjoint(locked)
    for name in ("dev", "locked"):
        per_group = Counter((r.service, r.fault) for r in split.cases(name))
        assert set(per_group.values()) == {3}


def test_registered_dev_groups_are_unchanged():
    # Registered on 2026-12-30 before any telemetry was opened. Changing this list is a new
    # evaluation, not a bug fix.
    assert {(r.service, r.fault) for r in split.cases("dev")} == {
        ("checkoutservice", "socket"),
        ("checkoutservice", "cpu"),
        ("currencyservice", "delay"),
        ("currencyservice", "mem"),
        ("emailservice", "disk"),
        ("emailservice", "loss"),
        ("productcatalogservice", "disk"),
        ("productcatalogservice", "socket"),
        ("recommendationservice", "mem"),
        ("recommendationservice", "delay"),
    }


def test_case_ids_reveal_nothing_about_the_label():
    words = set(split.SERVICES) | set(split.FAULTS)
    for ref in split.all_cases():
        assert ref.case_id.startswith("case_")
        assert not any(w in ref.case_id for w in words)


def test_unknown_split_is_rejected():
    with pytest.raises(ValueError, match="unknown split"):
        split.cases("test")  # type: ignore[arg-type]
