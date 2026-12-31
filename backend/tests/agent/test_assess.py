"""SRE-02, SRE-03: when a service is named, when nobody is, and what to look at next."""

from __future__ import annotations

from typing import Any

import pytest

from sre_agent.agent.assess import Assessment, assess
from sre_agent.domain.alert import Alert
from sre_agent.domain.inventory import Inventory, Service
from sre_agent.domain.observation import Observation
from sre_agent.domain.steps import SOURCE_OF, Call, Evidence
from sre_agent.tools.service import TOOLS
from tests.claims import SPEC, change, edge, metric, numbered, obs

NAMES = ("web", "checkout", "payment", "cart", "email")
INVENTORY = Inventory(services=tuple(Service(name=n) for n in NAMES))
ALERT = Alert(fingerprint="f", service="web", onset=SPEC.onset, severity="high")
LATER = SPEC.end + 3600

HEALTHY = [
    *metric("web"),
    *metric("checkout"),
    *metric("payment"),
    *metric("cart"),
    edge("web", "checkout"),
    edge("web", "cart"),
    edge("checkout", "payment"),
    obs("log", "error_logs", "payment", "healthy"),
]


def replaced(*new: Observation) -> list[Observation]:
    """The healthy system with some claims swapped for others about the same thing."""
    about = {(o.source, o.signal, o.service, o.peer) for o in new}
    return [o for o in HEALTHY if (o.source, o.signal, o.service, o.peer) not in about] + list(new)


PAYMENT_ERRORS = replaced(
    obs("metric", "error_rate", "payment", "deviating"),
    obs("trace", "own_errors", "payment", "deviating", failure_kind="application"),
    obs("log", "error_logs", "payment", "deviating"),
    obs("metric", "latency", "web", "deviating", at=1),
)
PAYMENT_UNREACHABLE = replaced(
    obs("trace", "call_errors", "payment", "deviating", peer="checkout", failure_kind="connection"),
    obs("trace", "address_mismatch", "payment", "deviating", peer="checkout"),
    obs("trace", "unmatched_calls", "payment", "context", peer="checkout"),
)
CHECKOUT_CUT_OFF = replaced(
    *(
        obs("trace", "call_errors", callee, "deviating", peer="checkout", failure_kind="connection")
        for callee in ("payment", "cart", "email")
    )
)
CHANGES_UNKNOWN = obs("change", "changes", None, "context", coverage="not_recorded")


def run(
    observations: list[Observation],
    *,
    down: tuple[str, ...] = (),
    now: int = LATER,
    alert: Alert = ALERT,
    until: dict[str, int] | None = None,
) -> Assessment:
    """Assess what is left after the tools in ``down`` failed."""
    lost = {SOURCE_OF[tool] for tool in down}
    calls = tuple(
        Call(
            tool=tool,
            round=1,
            args={},
            status="timeout" if tool in down else "ok",
            error_code="timeout" if tool in down else None,
            data_until=None if tool in down else (until or {}).get(tool, SPEC.end - 1),
        )
        for tool in SOURCE_OF
    )
    kept = numbered([o for o in observations if o.source not in lost])
    return assess(alert, INVENTORY, Evidence(calls=calls, observations=kept), now=now)


# --- naming and abstaining ---------------------------------------------------


def test_sources_that_agree_name_the_service() -> None:
    found = run(PAYMENT_ERRORS)
    assert found.leader is not None
    assert (found.leader.service, found.doubt, found.band) == ("payment", None, "high")


def test_nothing_abnormal_names_nobody() -> None:
    found = run(HEALTHY)
    assert (found.leader, found.doubt) == (None, "nothing_deviates")


def test_ambiguous_metrics_without_traces_name_nobody() -> None:
    """SRE-03 AC1. Everyone is slow, and only traces could say who started it."""
    slow = replaced(*(obs("metric", "latency", s, "deviating", ratio=3.0) for s in ("web", "checkout")))
    found = run(slow, down=("trace_sample",))
    assert (found.leader, found.doubt) == (None, "cause_or_victim")
    assert found.silent == {"trace_sample": "timeout"}
    assert found.next_check.tool == "trace_sample"
    assert set(found.next_check.args["services"]) == {"web", "checkout"}


def test_a_service_that_ran_out_of_something_can_be_named_without_traces() -> None:
    """Latency can be inherited from a callee. Its own memory cannot."""
    found = run(
        replaced(
            obs("metric", "memory", "cart", "deviating", ratio=9.0),
            obs("metric", "latency", "cart", "deviating", ratio=9.0),
            obs("metric", "latency", "web", "deviating", at=1, ratio=3.0),
        ),
        down=("trace_sample",),
    )
    assert found.leader is not None
    assert (found.leader.service, found.band) == ("cart", "low"), "a missing source caps the confidence"


def test_a_missing_source_that_could_reverse_the_order_names_nobody() -> None:
    observations = [
        *metric("cart", ("memory",)),
        *metric("payment", ("memory",)),
        obs("metric", "error_rate", "cart", "healthy"),
        edge("web", "cart"),
        edge("web", "payment"),
    ]
    found = run(observations, down=("search_logs",))
    assert found.doubt in ("missing_source", "too_close")
    assert found.leader is None
    assert found.next_check.tool == "search_logs"


def test_an_outside_call_explains_nobody_while_nobody_is_named() -> None:
    calls = obs("trace", "outside_calls", "cart", "context", address="cache:6379")
    twins = replaced(
        obs("trace", "own_errors", "cart", "deviating"),
        obs("trace", "own_errors", "payment", "deviating"),
        calls.model_copy(update={"first": SPEC.onset}),
    )
    found = run(twins)
    assert (found.leader, found.doubt, found.beyond) == (None, "too_close", ())


def test_two_services_that_fit_equally_well_name_nobody() -> None:
    twins = replaced(
        obs("metric", "memory", "cart", "deviating", ratio=9.0),
        obs("metric", "memory", "payment", "deviating", ratio=2.0),
    )
    found = run(twins)
    assert (found.leader, found.doubt) == (None, "too_close"), "a tie-break is not evidence"


SLOW_CART = [
    obs("metric", "latency", "cart", "deviating", ratio=4.0),
    obs("trace", "own_latency", "cart", "deviating"),
]
BUSY_DATABASE = [obs("metric", s, "email", "deviating", ratio=6.0) for s in ("cpu", "sockets")]  # no spans


def test_a_slow_service_is_not_blamed_while_an_unseen_one_ran_out_of_resources() -> None:
    """Databases rarely write spans. The time spent waiting for them looks like the caller's own."""
    found = run(replaced(*SLOW_CART, *BUSY_DATABASE))
    assert (found.leader, found.doubt) == (None, "unseen_suspect")
    assert [c.service for c in found.contenders] == ["cart", "email"]
    check = found.next_check
    assert (check.tool, check.args["services"], check.args["query"]) == ("search_logs", ["cart"], "email")


@pytest.mark.parametrize(
    "but",
    [
        pytest.param([obs("trace", "own_latency", "email", "healthy")], id="its own work was seen"),
        pytest.param([obs("metric", "memory", "cart", "deviating", ratio=9.0)], id="so did the slow one"),
        pytest.param(
            [obs("metric", s, "email", "deviating", ratio=6.0, at=3) for s in ("cpu", "sockets")],
            id="only minutes later",
        ),
    ],
)
def test_an_unseen_service_is_a_suspect_only_if_it_could_be_the_cause(but: list[Observation]) -> None:
    about = {(o.signal, o.service) for o in but}
    database = [o for o in BUSY_DATABASE if (o.signal, o.service) not in about]
    found = run(replaced(*SLOW_CART, *database, *but))
    assert found.leader is not None
    assert found.leader.service == "cart"


def test_strain_that_a_dead_dependency_could_have_caused_names_nobody() -> None:
    """All that fails at checkout leads to payment. Its own work is not measured, so is it busy with that?"""
    strained = [
        obs("metric", "cpu", "checkout", "deviating", ratio=4.0),
        obs("log", "error_logs", "checkout", "deviating"),
        obs("trace", "call_errors", "payment", "deviating", peer="checkout", failure_kind="connection"),
        edge("checkout", "email"),
        edge("checkout", "cart"),
    ]
    found = run(replaced(*strained))
    assert (found.leader, found.doubt) == (None, "cause_or_victim")
    assert [c.service for c in found.contenders] == ["checkout", "payment"]
    assert found.next_check.args["services"] == ["checkout", "payment"]

    measured = [obs("trace", signal, "checkout", "healthy") for signal in ("own_errors", "own_latency")]
    found = run(replaced(*strained, *measured))
    assert found.leader is not None
    assert found.leader.service == "payment"


def test_a_victim_is_not_a_rival() -> None:
    """An older trouble elsewhere takes payment's lead in time. Checkout is still only its victim."""
    found = run(
        [
            edge("checkout", "payment", bad=True),
            *metric("payment"),
            obs("log", "error_logs", "payment", "healthy"),
            *metric("cart", ("memory",), at=-9),
            obs("trace", "own_latency", "cart", "healthy"),
        ]
    )
    assert [(c.service, c.propagated_from) for c in found.ranked] == [
        ("payment", None),
        ("cart", None),
        ("checkout", "payment"),
    ]
    assert found.ranked[2].score > found.ranked[0].score
    assert (found.doubt, [c.service for c in found.contenders]) == (None, ["payment", "cart"])


def test_a_source_that_answered_with_nothing_usable_is_not_counted_as_silence() -> None:
    """SPEC §3.3: traces sampled away are as missing as traces that timed out."""
    slow = replaced(*(obs("metric", "latency", s, "deviating", ratio=3.0) for s in ("web", "checkout")))
    without = [o for o in slow if o.source != "trace"]
    empty = [*without, obs("trace", "own_errors", "web", "insufficient")]
    found = run(empty)
    assert found.silent == {"trace_sample": "no_data"}
    assert (found.leader, found.doubt) == (None, "cause_or_victim")


def test_unrecorded_changes_are_neither_a_failed_source_nor_a_reason_to_abstain() -> None:
    found = run([*PAYMENT_ERRORS, CHANGES_UNKNOWN])
    assert (found.silent, found.doubt) == ({}, None)


def test_one_source_alone_is_never_more_than_low_confidence() -> None:
    found = run(replaced(obs("metric", "memory", "cart", "deviating", ratio=9.0)))
    assert found.leader is not None
    assert found.band == "low"


# --- when it started ---------------------------------------------------------


def test_the_first_abnormal_time_is_read_from_the_affected_path() -> None:
    elsewhere = obs("metric", "memory", "email", "deviating", at=-9)
    found = run([*PAYMENT_ERRORS, elsewhere])
    assert found.first_abnormal == SPEC.onset, "nothing web calls reaches email"


@pytest.mark.parametrize("signal", ["route", "returned_errors", "returned_slowly"])
def test_what_users_and_callers_saw_counts_as_the_first_abnormal_time(signal: str) -> None:
    seen = obs("trace", signal, "checkout", "context", peer="web")
    found = run([*PAYMENT_ERRORS, seen.model_copy(update={"first": SPEC.onset - 60})])
    assert found.first_abnormal == SPEC.onset - 60


def test_without_traces_every_service_counts_as_the_affected_path() -> None:
    found = run(
        replaced(obs("metric", "memory", "email", "deviating", at=-2, ratio=9.0)), down=("trace_sample",)
    )
    assert found.first_abnormal == SPEC.onset - 120


def test_the_fault_interval_starts_no_later_than_its_first_effect() -> None:
    """SRE-02 AC3. A cause cannot begin after something it caused."""
    found = run(
        replaced(
            obs("trace", "own_errors", "payment", "deviating", at=3, failure_kind="application"),
            obs("log", "error_logs", "payment", "deviating", at=2),
            obs("metric", "latency", "web", "deviating", at=1),
        )
    )
    assert found.leader is not None
    assert found.first_abnormal == SPEC.onset + 60
    assert found.interval == (SPEC.onset + 60, None), "still going on"


def test_the_fault_interval_ends_when_everything_recovered() -> None:
    found = run(
        replaced(
            obs("trace", "own_errors", "payment", "deviating", until=5, failure_kind="application"),
            obs("log", "error_logs", "payment", "deviating", until=6),
        )
    )
    assert found.interval == (SPEC.onset, SPEC.onset + 360)


# --- changes (SRE-02 AC4) ----------------------------------------------------


@pytest.mark.parametrize(
    ("deployed", "at", "linked"),
    [
        ("payment", -2, True),  # the leader began to fail after its own deploy
        ("payment", 4, False),  # it was failing already
        ("cart", -2, False),  # another service: suspicious timing and nothing else
        ("payment", -300, False),  # in the baseline too, so it cannot explain a difference from it
    ],
)
def test_a_change_is_tied_to_the_fault_only_by_an_observation(deployed: str, at: int, linked: bool) -> None:
    deploy = change(deployed, at)
    found = run([*PAYMENT_ERRORS, deploy])
    assert found.leader is not None
    assert found.leader.service == "payment", "a change never moves the ranking"
    assert [o.source_event_id for o in found.linked] == ([deploy.source_event_id] if linked else [])
    assert [o.source_event_id for o in found.unlinked] == ([] if linked else [deploy.source_event_id])


def test_errors_on_only_the_new_version_tie_a_deploy_to_the_fault() -> None:
    versions: list[dict[str, Any]] = [
        {"version": "v1", "requests": 900, "judged": 900, "errors": 0, "first": SPEC.start, "last": SPEC.end},
        {
            "version": "v2",
            "requests": 300,
            "judged": 300,
            "errors": 240,
            "first": SPEC.onset - 60,
            "last": SPEC.end,
        },
    ]
    split = obs("trace", "version", "payment", "context", versions=versions)
    assert [o.signal for o in run([*PAYMENT_ERRORS, split]).linked] == ["version"]

    both = [{**v, "errors": v["requests"] // 2} for v in versions]
    same = obs("trace", "version", "payment", "context", versions=both)
    assert run([*PAYMENT_ERRORS, same]).linked == ()


def test_a_config_change_at_the_caller_explains_an_unreachable_callee() -> None:
    at_caller, at_bystander = change("checkout", -1, "config"), change("cart", -1, "config")
    found = run([*PAYMENT_UNREACHABLE, at_caller, at_bystander])
    assert found.leader is not None
    assert (found.leader.service, found.leader.failure_mode) == ("payment", "connectivity")
    assert [o.service for o in found.linked] == ["checkout"]
    assert [o.service for o in found.unlinked] == ["cart"]


# --- what to look at next ----------------------------------------------------

SITUATIONS: dict[str, tuple[list[Observation], tuple[str, ...]]] = {
    "nothing deviates": (HEALTHY, ()),
    "no answers at all": ([], tuple(SOURCE_OF)),
    "too close": (
        replaced(
            obs("metric", "memory", "cart", "deviating", ratio=9.0),
            obs("metric", "memory", "payment", "deviating", ratio=2.0),
        ),
        (),
    ),
    "application error": (PAYMENT_ERRORS, ()),
    "changes not recorded": ([*PAYMENT_ERRORS, CHANGES_UNKNOWN], ()),
    "change tool down": (PAYMENT_ERRORS, ("list_changes",)),
    "linked change": ([*PAYMENT_ERRORS, change("payment", -2)], ()),
    "unreachable": (PAYMENT_UNREACHABLE, ()),
    "unreachable, changes not recorded": ([*PAYMENT_UNREACHABLE, CHANGES_UNKNOWN], ()),
    "cut off": (CHECKOUT_CUT_OFF, ()),
    "cut off, changes not recorded": ([*CHECKOUT_CUT_OFF, CHANGES_UNKNOWN], ()),
    "saturation": (replaced(obs("metric", "memory", "cart", "deviating", ratio=9.0)), ()),
    "an unseen suspect": (replaced(*SLOW_CART, *BUSY_DATABASE), ()),
    "metrics down": (PAYMENT_ERRORS, ("metric_window",)),
    "logs down": (PAYMENT_ERRORS, ("search_logs",)),
}


@pytest.mark.parametrize("name", SITUATIONS)
def test_the_next_check_is_a_call_that_the_tools_accept(name: str) -> None:
    """SRE-03 AC1: tool and parameters, not generic advice."""
    observations, down = SITUATIONS[name]
    check = run(observations, down=down).next_check
    asked = TOOLS[check.tool].arguments.model_validate(check.args)
    assert set(asked.services) <= set(NAMES)
    assert check.service in (None, *asked.services)
    assert check.query.endswith("?")


def test_when_nothing_answered_the_next_check_starts_with_metrics() -> None:
    found = run([], down=tuple(SOURCE_OF))
    assert (found.doubt, found.next_check.tool) == ("nothing_deviates", "metric_window")
    assert set(found.silent) == set(SOURCE_OF)


def test_a_diagnosis_without_a_known_change_asks_what_changed() -> None:
    check = run(PAYMENT_ERRORS).next_check
    assert (check.tool, check.service) == ("list_changes", "payment")
    assert check.args["end"] - check.args["start"] == 24 * 3600


def test_when_changes_are_not_recorded_it_does_not_ask_for_them_again() -> None:
    assert run([*PAYMENT_ERRORS, CHANGES_UNKNOWN]).next_check.tool == "search_logs"


def test_a_broken_connection_is_followed_up_where_it_was_noticed() -> None:
    """The callee knows nothing about calls that never arrived. The caller's log does."""
    for observations, service, word in (
        (PAYMENT_UNREACHABLE, "payment", "payment"),
        (CHECKOUT_CUT_OFF, "checkout", "connection"),
    ):
        found = run([*observations, CHANGES_UNKNOWN])
        assert found.leader is not None
        assert (found.leader.service, found.leader.failure_mode) == (service, "connectivity")
        check = found.next_check
        asked = (check.tool, check.args["services"], check.args["query"])
        assert asked == ("search_logs", ["checkout"], word)


# --- being honest about the data (SRE-03 AC3) --------------------------------


def test_partial_windows_are_reported_with_their_sizes() -> None:
    notes = ["baseline covers 12 of 30 buckets"]
    short = obs("metric", "cpu", "cart", "healthy", partial=True, notes=notes)
    [warning] = [w for w in run(replaced(short)).warnings if "metric_window" in w]
    assert "1 of 16" in warning
    assert "baseline covers 12 of 30 buckets" in warning
    assert "1,600 samples" in warning


def test_what_could_not_be_judged_is_named() -> None:
    """Silence about it would read as if it had been looked at and found healthy."""
    unknown = [
        obs("trace", "own_errors", "web", "insufficient"),
        obs("trace", "own_spans", "cart", "insufficient"),
        obs("trace", "own_spans", "email", "insufficient"),
        edge("checkout", "payment").model_copy(update={"verdict": "insufficient"}),
        *(obs("metric", "error_rate", name, "insufficient") for name in NAMES),
    ]
    warnings = run(replaced(*unknown)).warnings
    assert warnings == (
        "metric_window could not judge 5 of 21 comparisons: error rate of web, checkout, payment and 2 more.",
        "trace_sample could not judge 4 of 6 comparisons: own errors of web; own requests of cart, email; "
        "call time of checkout → payment.",
    )


def test_data_that_stops_early_is_reported_as_stale() -> None:
    found = run(PAYMENT_ERRORS, until={"search_logs": SPEC.end - 300})
    [warning] = [w for w in found.warnings if "search_logs" in w]
    assert "5 min" in warning
    assert found.data_as_of == SPEC.end - 300


def test_a_window_that_has_not_finished_yet_says_so_instead_of_calling_data_stale() -> None:
    now = SPEC.onset + 150
    found = run(PAYMENT_ERRORS, now=now, until=dict.fromkeys(SOURCE_OF, now - 5))
    assert any("2 of 10 minutes" in w for w in found.warnings)
    assert not any("stale" in w for w in found.warnings)


def test_unrecorded_changes_are_a_warning() -> None:
    assert CHANGES_UNKNOWN.summary in run([*PAYMENT_ERRORS, CHANGES_UNKNOWN]).warnings


def test_a_complete_window_has_no_warnings() -> None:
    assert run(PAYMENT_ERRORS).warnings == ()


def test_the_alert_sets_how_long_the_incident_window_is() -> None:
    alert = ALERT.model_copy(update={"window_seconds": 1000})
    assert alert.window.incident == 17
    assert ALERT.window == SPEC
