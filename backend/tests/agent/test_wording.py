"""SRE-02 and SRE-03 as a reader sees them: the report a person gets when no model words it."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sre_agent.agent.wording import compose
from sre_agent.domain.observation import Observation
from sre_agent.domain.report import CutShort, Provenance, Report
from sre_agent.tools.arguments import SearchLogsArguments
from tests.agent.test_assess import (
    CHANGES_UNKNOWN,
    CHECKOUT_CUT_OFF,
    HEALTHY,
    PAYMENT_ERRORS,
    PAYMENT_UNREACHABLE,
    SITUATIONS,
    replaced,
    run,
)
from tests.claims import SPEC, change, edge, metric, numbered, obs

MADE = Provenance(wall_time_ms=1200)


def report(
    observations: list[Observation], *, down: tuple[str, ...] = (), cut_short: CutShort | None = None
) -> Report:
    return compose(run(observations, down=down), provenance=MADE, cut_short=cut_short)


def ids(observations: list[Observation], *signals: str, service: str) -> set[str]:
    return {
        o.evidence_id or "" for o in numbered(observations) if o.signal in signals and o.service == service
    }


def test_a_diagnosis_states_who_since_when_and_on_what_evidence() -> None:
    """SRE-02 AC1 to AC3."""
    said = report(PAYMENT_ERRORS)
    assert (said.state, said.suspected_service, said.failure_mode) == (
        "complete",
        "payment",
        "application_error",
    )
    assert said.fault_interval.start == datetime.fromtimestamp(SPEC.onset, UTC)
    assert said.fault_interval.end is None
    assert "payment" in said.hypothesis
    assert ids(PAYMENT_ERRORS, "own_errors", "error_logs", "error_rate", service="payment") <= set(
        said.evidence_ids
    )
    assert ids(PAYMENT_ERRORS, "cpu", "memory", service="payment") <= set(said.counter_evidence_ids)
    assert said.alternatives or said.next_check


@pytest.mark.parametrize("name", SITUATIONS)
def test_every_cited_id_was_collected(name: str) -> None:
    observations, down = SITUATIONS[name]
    said = report(observations, down=down)
    stored = {o.evidence_id for o in numbered(observations)}
    cited = {*said.evidence_ids, *said.counter_evidence_ids}
    for h in said.hypotheses:
        cited |= {*h.evidence_ids, *h.counter_evidence_ids}
    assert cited <= stored


def test_an_abstention_names_no_service_as_the_cause() -> None:
    """SRE-03 AC1 and AC2."""
    slow = replaced(*(obs("metric", "latency", s, "deviating", ratio=3.0) for s in ("web", "checkout")))
    said = report(slow, down=("trace_sample",))
    assert (said.state, said.suspected_service, said.hypotheses) == ("insufficient_evidence", None, ())
    assert said.failed_sources == ("trace_sample",)
    assert said.next_check is not None
    assert said.next_check.tool == "trace_sample"
    for text in (said.hypothesis, *said.alternatives):
        assert "web" not in text
        assert "checkout" not in text


def test_a_healthy_window_is_reported_as_such() -> None:
    said = report(HEALTHY)
    assert said.state == "insufficient_evidence"
    assert "No service" in said.hypothesis


def test_a_recent_change_is_only_a_hypothesis() -> None:
    """SRE-02 AC4: it is listed, it ranks last, and it does not move the suspect."""
    deploy = change("cart", -2)
    said = report([*PAYMENT_ERRORS, deploy])
    assert said.suspected_service == "payment"
    last = said.hypotheses[-1]
    assert (last.service, last.confidence_band) == ("cart", "low")
    assert last.rank == len(said.hypotheses) > 1
    assert last.evidence_ids == tuple(ids([*PAYMENT_ERRORS, deploy], "deploy", service="cart"))
    assert "release 14" not in said.hypothesis


def test_a_change_that_an_observation_ties_to_the_fault_joins_the_leading_hypothesis() -> None:
    deploy = change("payment", -2, version="v2")
    observations = [*PAYMENT_ERRORS, deploy]
    said = report(observations)
    assert said.hypotheses[0].service == "payment"
    assert "release 14" in said.hypothesis
    assert "Timing alone" not in said.hypothesis, "here there is more than timing"
    assert ids(observations, "deploy", service="payment") <= set(said.evidence_ids)
    assert not any("release 14" in a for a in said.alternatives)


def test_an_unreachable_service_carries_the_caveat_about_missing_spans() -> None:
    """SPEC §3.2: the connection error and the address are the evidence, the missing spans are not."""
    said = report(PAYMENT_UNREACHABLE)
    assert (said.suspected_service, said.failure_mode) == ("payment", "connectivity")
    assert "inconclusive" in said.hypothesis
    assert ids(
        PAYMENT_UNREACHABLE, "call_errors", "address_mismatch", "unmatched_calls", service="payment"
    ) <= set(said.evidence_ids)


def outside(service: str, address: str | None, *, at: int | None = 0) -> Observation:
    """What was seen of calls that leave the inventory. ``at`` is None while nothing is wrong with them."""
    seen = obs("trace", "outside_calls", service, "context", address=address)
    changes = {
        "source_event_id": f"outside_calls:>{service}#{address}",
        "summary": f"{service} calls to {address}",
    }
    return seen.model_copy(update=changes | {"first": None if at is None else SPEC.onset + at * 60})


def test_calls_that_leave_the_inventory_are_mentioned_when_they_went_wrong_too() -> None:
    failing, fine = outside("payment", "cards.example.com:443"), outside("payment", "db:5432", at=None)
    elsewhere = outside("cart", "cache:6379")
    observations = [*PAYMENT_ERRORS, fine, elsewhere, failing]
    said = report(observations)
    assert said.suspected_service == "payment"
    assert (
        "The cause may lie outside the inventory: payment calls to cards.example.com:443" in said.hypothesis
    )
    assert "db:5432" not in said.hypothesis
    assert "cache:6379" not in said.hypothesis
    [cited] = {o.evidence_id for o in numbered(observations) if o.signal == "outside_calls"} & set(
        said.evidence_ids
    )
    assert cited == numbered(observations)[-1].evidence_id
    assert said.next_check is not None
    assert (said.next_check.tool, said.next_check.args["query"]) == ("search_logs", "cards.example.com")


def test_only_a_few_outside_calls_are_told() -> None:
    hosts = [outside("payment", f"host{n}:443") for n in range(3)]
    observations = [*PAYMENT_ERRORS, *hosts]
    said = report(observations)
    told = [n for n in range(3) if f"host{n}:443" in said.hypothesis]
    cited = [
        o
        for o in numbered(observations)
        if o.signal == "outside_calls" and o.evidence_id in said.evidence_ids
    ]
    assert len(told) == len(cited) == 2


def test_the_search_for_a_very_long_address_is_one_the_tool_accepts() -> None:
    said = report([*PAYMENT_ERRORS, outside("payment", "x" * 300 + ":443")])
    assert said.next_check is not None
    SearchLogsArguments(**said.next_check.args)


def test_an_outside_call_that_went_wrong_afterwards_explains_nothing() -> None:
    said = report([*PAYMENT_ERRORS, outside("payment", "cards.example.com:443", at=4)])
    assert "cards.example.com" not in said.hypothesis


def test_an_outside_call_says_nothing_about_a_service_whose_own_work_is_fine() -> None:
    said = report([*PAYMENT_UNREACHABLE, outside("payment", "cards.example.com:443")])
    assert "cards.example.com" not in said.hypothesis


def test_a_service_that_reaches_nothing_is_not_said_to_be_unreachable() -> None:
    said = report(CHECKOUT_CUT_OFF)
    assert (said.suspected_service, said.failure_mode) == ("checkout", "connectivity")
    assert said.hypothesis.startswith("checkout cannot reach what it depends on: its own connections fail")
    assert "be reached" not in said.hypothesis


def test_a_service_that_lost_its_database_is_said_to_have_lost_it() -> None:
    lost = obs("trace", "own_errors", "payment", "deviating", failure_kind="connection")
    rest = [o for o in PAYMENT_ERRORS if o.signal != "own_errors"]
    said = report([*rest, lost, CHANGES_UNKNOWN])
    assert (said.suspected_service, said.failure_mode) == ("payment", "connectivity")
    assert said.hypothesis.startswith("payment cannot reach what it depends on: its own connections fail")
    assert lost.summary in said.hypothesis
    assert said.next_check is not None
    assert (said.next_check.tool, said.next_check.args["query"]) == ("search_logs", "connection")


def test_the_runner_up_is_an_alternative_with_a_reason() -> None:
    both = [*PAYMENT_ERRORS, *[o for o in metric("email", ("memory",), at=4) if o.verdict == "deviating"]]
    said = report(both)
    # Its largest shortfall: 0.3 for path coverage, against 0.2 for corroboration and 0.08 for being later.
    assert any("email" in a and "fewer of the failing calls touch it" in a for a in said.alternatives)
    assert [h.service for h in said.hypotheses] == ["payment", "email"]
    assert all(h.alternative_or_missing_check for h in said.hypotheses)


def test_a_service_that_only_passes_the_failure_on_is_no_rival_explanation() -> None:
    observations = replaced(
        obs("trace", "call_latency", "payment", "deviating", peer="checkout"),
        obs("trace", "own_latency", "payment", "deviating"),
        obs("metric", "latency", "payment", "deviating", ratio=4.0),
        obs("metric", "latency", "checkout", "deviating", ratio=3.0),
    )
    said = report(observations)
    assert said.suspected_service == "payment"
    assert [h.service for h in said.hypotheses] == ["payment"]
    assert any(c.service == "checkout" and c.propagated_from == "payment" for c in said.candidates)
    assert "checkout" in said.hypothesis, "a reader sees the alerting service explained"


def test_a_failure_is_followed_all_the_way_up_to_the_alert() -> None:
    """Payment hangs, checkout gives up on it, and web, where the alert fired, gives up on checkout."""
    observations = replaced(
        obs("trace", "call_latency", "payment", "deviating", peer="checkout"),
        obs("trace", "call_errors", "checkout", "deviating", peer="web", failure_kind="timeout"),
        obs("metric", "latency", "web", "deviating", ratio=3.0),
        obs("metric", "latency", "checkout", "deviating", ratio=3.0),
        edge("checkout", "cart"),
        edge("checkout", "email"),
    )
    said = report(observations)
    assert {c.service: c.propagated_from for c in said.candidates} == {
        "payment": None,
        "checkout": "payment",
        "web": "checkout",
    }
    assert "What is wrong at checkout and web follows from it." in said.hypothesis


def test_a_source_that_failed_is_named_as_a_missing_check() -> None:
    said = report(PAYMENT_ERRORS, down=("search_logs",))
    assert said.suspected_service == "payment"
    assert said.failed_sources == ("search_logs",)
    assert any("search_logs" in a for a in said.alternatives)


def test_an_investigation_that_was_cut_short_is_marked_partial() -> None:
    assert report(PAYMENT_ERRORS, cut_short="time_budget").state == "partial"
    empty = report([], down=("metric_window", "trace_sample", "search_logs", "list_changes"))
    assert empty.state == "insufficient_evidence"


def test_the_whole_ranking_is_kept_with_its_arithmetic() -> None:
    said = report(PAYMENT_ERRORS)
    top = said.candidates[0]
    assert top.service == "payment"
    total = 0.2 * top.earliness + 0.3 * top.path_coverage + 0.3 * top.corroboration
    assert top.score == pytest.approx(total - 0.2 * top.counter_evidence, abs=1e-3)
