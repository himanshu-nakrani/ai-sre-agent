"""SPEC §8.2: four terms, computed in code, that find the first failing service and not its victims."""

import random

import pytest
from hypothesis import given
from hypothesis import strategies as st

from sre_agent.domain.observation import Observation
from sre_agent.domain.ranking import WEIGHTS, Candidate, Weights, rank
from tests.claims import SPEC, edge, metric, obs


def top(candidates: list[Candidate]) -> str:
    return candidates[0].service


def of(service: str, candidates: list[Candidate]) -> Candidate:
    return next(c for c in candidates if c.service == service)


def unreachable(callee: str, caller: str, kind: str = "connection") -> Observation:
    return obs("trace", "call_errors", callee, "deviating", peer=caller, failure_kind=kind)


def works(service: str) -> list[Observation]:
    """Its own part of every request was measured, and it is as good as before."""
    return [obs("trace", signal, service, "healthy") for signal in ("own_errors", "own_latency")]


SLOW_CALLER_NETWORK = [
    *metric("web", ("latency",)),
    *metric("reco", ("latency",)),
    *metric("catalog"),
    *metric("cart"),
    edge("web", "reco", bad=True),
    edge("reco", "catalog", bad=True),
    edge("web", "catalog"),
    edge("web", "cart"),
    edge("checkout", "catalog"),
]


def test_weights_are_the_registered_ones() -> None:
    """DECISIONS §4. Whoever changes one has to change it here as well, before any locked run."""
    assert Weights(0.2, 0.3, 0.3, 0.2) == WEIGHTS


def test_the_service_every_failing_path_shares_beats_its_callee() -> None:
    ranked = rank(SLOW_CALLER_NETWORK, SPEC)
    assert top(ranked) == "reco"
    assert ranked[0].terms.path_coverage == 1
    catalog = next(c for c in ranked if c.service == "catalog")
    assert catalog.terms.path_coverage == 0.5
    assert catalog.terms.counter_evidence > ranked[0].terms.counter_evidence


def test_a_caller_slowed_by_its_callee_is_a_propagated_symptom() -> None:
    ranked = rank(
        [
            *metric("web", ("latency",)),
            *metric("currency", ("latency",)),
            edge("web", "currency", bad=True),
            edge("web", "cart"),
        ],
        SPEC,
    )
    assert top(ranked) == "currency"
    web = next(c for c in ranked if c.service == "web")
    assert web.propagated_from == "currency"
    assert web.terms.earliness == 0
    assert web.terms.corroboration == 0


def test_an_error_that_starts_in_payment_clears_checkout_and_the_frontend() -> None:
    ranked = rank(
        [
            *[obs("metric", "error_rate", s, "deviating") for s in ("web", "checkout", "payment")],
            obs("trace", "own_errors", "payment", "deviating", failure_kind="application"),
            obs("trace", "own_errors", "checkout", "healthy"),
            obs("trace", "own_errors", "web", "healthy"),
            edge("web", "checkout", signal="call_errors"),
            edge("checkout", "payment", signal="call_errors"),
            edge("checkout", "cart", signal="call_errors"),
        ],
        SPEC,
    )
    assert top(ranked) == "payment"
    assert ranked[0].failure_mode == "application_error"
    assert {c.service: c.propagated_from for c in ranked[1:]} == {"checkout": "payment", "web": "payment"}


def test_an_unreachable_callee_ranks_first_as_a_connectivity_failure() -> None:
    ranked = rank(
        [
            obs("metric", "error_rate", "web", "deviating"),
            obs("metric", "error_rate", "checkout", "deviating"),
            *metric("payment"),
            obs("trace", "call_errors", "payment", "deviating", peer="checkout", failure_kind="connection"),
            obs("trace", "address_mismatch", "payment", "deviating", peer="checkout"),
            edge("web", "checkout", signal="call_errors"),
            edge("checkout", "cart", signal="call_errors"),
            edge("checkout", "currency", signal="call_errors"),
            obs("log", "dependency_logs", "checkout", "deviating"),
        ],
        SPEC,
    )
    assert top(ranked) == "payment"
    assert ranked[0].failure_mode == "connectivity"


SHOP = [  # what works while something is wrong between checkout and payment
    *[edge("web", callee) for callee in ("cart", "currency", "catalog")],
    *[edge("checkout", callee) for callee in ("cart", "currency", "shipping", "email")],
    *works("web"),
    *works("checkout"),
    *metric("payment"),
]


def test_the_load_that_a_dead_dependency_causes_does_not_make_its_caller_a_rival() -> None:
    """Every retry costs the caller CPU and a socket, and it complains about failed orders."""
    ranked = rank(
        [
            *SHOP,
            edge("web", "checkout"),
            *metric("checkout", ("cpu", "sockets", "latency")),
            obs("log", "error_logs", "checkout", "deviating"),
            unreachable("payment", "checkout"),
        ],
        SPEC,
    )
    assert (top(ranked), ranked[0].failure_mode) == ("payment", "connectivity")
    checkout = of("checkout", ranked)
    assert checkout.propagated_from == "payment"
    assert (checkout.terms.earliness, checkout.terms.corroboration) == (0, 0)
    assert checkout.supporting == (), "nothing speaks for it that payment does not explain"
    assert {"cpu", "sockets", "error_logs", "call_errors"} <= {o.signal for o in checkout.counter}


@pytest.mark.parametrize("unknown", ["own_latency", "own_errors"])
def test_a_saturated_caller_stays_a_suspect_unless_its_own_work_was_seen_to_be_fine(unknown: str) -> None:
    seen = [o for o in SHOP if (o.service, o.signal) != ("checkout", unknown)]
    ranked = rank(
        [*seen, edge("web", "checkout"), *metric("checkout", ("cpu",)), unreachable("payment", "checkout")],
        SPEC,
    )
    checkout = of("checkout", ranked)
    assert (checkout.propagated_from, checkout.perhaps_from) == (None, "payment")
    assert "metric" in checkout.sources
    assert checkout.failure_mode == "saturation", "it reaches everyone else, so it is not cut off"


def test_a_saturated_caller_is_not_cleared_by_a_callee_in_the_same_shape() -> None:
    """One failing call between the two is all there is. Nothing says which end is at fault."""
    pair = [edge("checkout", "payment", bad=True), *works("checkout"), *works("payment"), *metric("payment")]
    assert of("checkout", rank([*pair, *metric("checkout", ("latency",))], SPEC)).propagated_from == "payment"
    strained = of("checkout", rank([*pair, *metric("checkout", ("cpu",))], SPEC))
    assert (strained.propagated_from, strained.perhaps_from) == (None, None)


def test_failing_callers_are_explained_by_the_one_callee_that_is_worse_off() -> None:
    """Checkout hangs on payment, so web gives up on checkout. Both of its sides fail, and it is a victim."""
    ranked = rank(
        [
            *SHOP,
            *metric("web", ("latency",)),
            *metric("checkout", ("latency",)),
            edge("web", "checkout", bad=True, signal="call_errors"),
            edge("checkout", "payment", bad=True),
        ],
        SPEC,
    )
    assert top(ranked) == "payment"
    assert of("checkout", ranked).propagated_from == "payment"
    assert of("web", ranked).propagated_from == "checkout"


def test_a_service_that_fails_on_both_sides_is_no_victim_of_two_callees() -> None:
    ranked = rank(
        [
            *SHOP,
            edge("web", "checkout", bad=True),
            edge("checkout", "payment", bad=True),
            edge("checkout", "email", bad=True),
        ],
        SPEC,
    )
    assert of("checkout", ranked).propagated_from is None, "it is all that the three have in common"


def test_an_explained_service_never_comes_before_one_that_is_not() -> None:
    """Whatever the scores are: something else accounts for all that was seen at it."""
    ranked = rank(
        [
            *metric("bystander", ("cpu",), at=-9),
            *metric("payment"),
            obs("log", "error_logs", "payment", "healthy"),
            *[edge("web", s) for s in ("cart", "currency", "catalog")],
            edge("web", "payment", bad=True),
            *[edge(s, "payment") for s in ("kiosk", "app")],
            obs("metric", "latency", "web", "deviating"),
        ],
        SPEC,
    )
    explained = [c.propagated_from is not None for c in ranked]
    assert explained == sorted(explained)


def test_slow_work_for_one_caller_counts_although_the_service_as_a_whole_is_fine() -> None:
    ranked = rank(
        [
            *metric("reco", ("latency",)),
            *metric("catalog"),
            *works("reco"),
            *works("catalog"),
            obs("trace", "own_latency", "catalog", "deviating", peer="reco"),
            *[edge(caller, "catalog") for caller in ("web", "shop", "reco")],
        ],
        SPEC,
    )
    assert (top(ranked), ranked[0].failure_mode) == ("catalog", "latency")
    assert of("reco", ranked).propagated_from == "catalog"
    against = {(o.signal, o.verdict, o.peer) for o in ranked[0].counter}
    assert ("own_latency", "healthy", None) in against, "the reader is told that most requests are fine"


def test_a_call_that_took_too_long_is_not_a_failed_connection() -> None:
    late = [*SHOP, edge("web", "checkout"), unreachable("payment", "checkout", kind="timeout")]
    assert (top(rank(late, SPEC)), rank(late, SPEC)[0].failure_mode) == ("payment", "latency")
    refused = [*late[:-1], unreachable("payment", "checkout", kind="application")]
    assert rank(refused, SPEC)[0].failure_mode == "application_error"


def test_a_service_that_reaches_nothing_has_lost_its_own_connection() -> None:
    alone = [
        *[unreachable(callee, "checkout") for callee in ("cart", "currency", "payment")],
        *[edge("web", callee) for callee in ("cart", "currency")],
    ]
    ranked = rank(alone, SPEC)
    assert (top(ranked), ranked[0].failure_mode) == ("checkout", "connectivity")
    slow = rank([*alone, edge("web", "checkout", bad=True)], SPEC)
    assert (top(slow), slow[0].failure_mode) == ("checkout", "connectivity")
    assert slow[0].unreached_by == (), "web gets through to it, and only waits"


def test_a_service_that_reaches_only_some_of_its_callees_may_be_out_of_sockets() -> None:
    most = [
        *[unreachable(callee, "checkout") for callee in ("cart", "currency", "payment")],
        *[edge("web", callee) for callee in ("cart", "currency")],
        edge("checkout", "email"),
    ]
    assert (top(rank(most, SPEC)), rank(most, SPEC)[0].failure_mode) == ("checkout", "connectivity")
    busy = rank([*most, *metric("checkout", ("sockets",))], SPEC)
    assert (top(busy), busy[0].failure_mode) == ("checkout", "saturation")


def test_a_service_that_cannot_reach_something_without_a_name_has_a_connectivity_fault() -> None:
    """Its database is no service of the inventory, so the failed connections show inside its own requests."""

    def cart(kind: str, *more: Observation) -> Candidate:
        own = obs("trace", "own_errors", "cart", "deviating", failure_kind=kind)
        ranked = rank([own, edge("web", "cart"), *more], SPEC)
        assert top(ranked) == "cart"
        return ranked[0]

    assert cart("connection").failure_mode == "connectivity"
    assert cart("connection").unreached_by == (), "its callers do get through to it"
    assert cart("connection", *metric("cart", ("sockets",))).failure_mode == "saturation"
    assert cart("application").failure_mode == "application_error"
    assert cart("timeout").failure_mode == "application_error"
    cut_off = unreachable("payment", "cart")
    assert cart("connection", cut_off).failure_mode == "connectivity"
    strained = metric("cart", ("sockets",))
    assert cart("connection", cut_off, *strained).failure_mode == "connectivity", "it gets through to nobody"
    assert cart("application", cut_off).failure_mode == "application_error", "it is broken itself"


def test_failing_at_ones_own_work_points_at_nobody_else_however_many_neighbours_are_fine() -> None:
    neighbours = [
        *[edge("checkout", callee) for callee in ("cart", "currency", "email")],
        edge("web", "cart"),
    ]
    itself = obs("trace", "own_errors", "checkout", "deviating", failure_kind="application")
    [found] = rank([*neighbours, edge("web", "checkout"), itself], SPEC)
    assert (found.service, found.sources) == ("checkout", ("trace",))
    calls = [edge("web", callee) for callee in ("ad", "currency", "email", "shipping")]
    ends = rank([*neighbours, *calls, edge("web", "checkout", bad=True)], SPEC)
    assert (top(ends), of("checkout", ends).sources) == ("checkout", ()), "one failing call has two ends"


def test_a_dependency_log_line_never_corroborates_its_writer() -> None:
    base = [obs("trace", "call_errors", "email", "deviating", peer="checkout"), edge("checkout", "cart")]
    with_log = [*base, obs("log", "dependency_logs", "checkout", "deviating")]
    before = {c.service: c.terms.corroboration for c in rank(base, SPEC)}
    after = {c.service: c.terms.corroboration for c in rank(with_log, SPEC)}
    assert before == after


def test_a_change_adds_nothing_to_any_score() -> None:
    before = {c.service: c.score for c in rank(SLOW_CALLER_NETWORK, SPEC)}
    for changed in ("reco", "catalog", "cart"):  # the leading suspect, another one, and a healthy service
        change = obs("change", "deploy", changed, "context")
        after = {c.service: c.score for c in rank([*SLOW_CALLER_NETWORK, change], SPEC)}
        assert before == after


def test_a_healthy_service_is_not_a_candidate() -> None:
    assert "cart" not in {c.service for c in rank(SLOW_CALLER_NETWORK, SPEC)}
    assert rank([*metric("web"), *metric("cart")], SPEC) == []


def test_insufficient_evidence_counts_neither_for_nor_against() -> None:
    thin = obs("trace", "own_errors", "reco", "insufficient")
    assert rank(SLOW_CALLER_NETWORK, SPEC)[0].score == rank([*SLOW_CALLER_NETWORK, thin], SPEC)[0].score


def test_the_earlier_deviation_ranks_higher_when_all_else_is_equal() -> None:
    ranked = rank([*metric("late", ("cpu",), at=5), *metric("early", ("cpu",), at=0)], SPEC)
    assert [c.service for c in ranked] == ["early", "late"]
    assert ranked[1].terms.earliness == pytest.approx(0.5)


def test_a_failed_source_is_not_counted_as_silent() -> None:
    evidence = metric("cart", ("cpu",))
    assert rank(evidence, SPEC)[0].terms.corroboration == pytest.approx(1 / 3)
    lost = rank(evidence, SPEC, failed_sources=frozenset({"trace", "log"}))
    assert lost[0].terms.corroboration == 1


def test_a_later_conclusive_look_replaces_an_earlier_one() -> None:
    first = obs("metric", "cpu", "cart", "deviating")
    second = first.model_copy(update={"verdict": "healthy", "first": None, "source_event_id": "again"})
    assert rank([first, second], SPEC) == []
    unclear = second.model_copy(update={"verdict": "insufficient"})
    assert top(rank([first, unclear], SPEC)) == "cart"


def test_a_candidate_cites_what_supports_it_and_what_does_not() -> None:
    leader = rank(SLOW_CALLER_NETWORK, SPEC)[0]
    assert {o.signal for o in leader.supporting} == {"latency", "call_latency"}
    assert {o.signal for o in leader.counter} == {"cpu", "memory", "sockets"}
    assert not set(leader.supporting) & set(leader.counter)


@given(st.randoms(use_true_random=False))
def test_ranking_does_not_depend_on_the_order_evidence_arrived(rng: random.Random) -> None:
    shuffled = list(SLOW_CALLER_NETWORK)
    rng.shuffle(shuffled)
    assert [(c.service, c.score) for c in rank(shuffled, SPEC)] == [
        (c.service, c.score) for c in rank(SLOW_CALLER_NETWORK, SPEC)
    ]


@given(
    st.lists(
        st.tuples(
            st.sampled_from(["metric", "trace", "log"]),
            st.sampled_from(["a", "b", "c", "d"]),
            st.sampled_from(["a", "b", "c", "d", None]),
            st.sampled_from(["deviating", "healthy", "insufficient"]),
            st.integers(-29, 9),
        ),
        max_size=30,
    )
)
def test_every_term_stays_between_zero_and_one(rows: list[tuple[str, str, str | None, str, int]]) -> None:
    signal = {"metric": "cpu", "trace": "call_errors", "log": "error_logs"}
    evidence = [
        obs(src, signal[src] if peer or src != "trace" else "own_errors", svc, verdict, peer=peer, at=at)
        for src, svc, peer, verdict, at in rows
        if peer != svc
    ]
    for candidate in rank(evidence, SPEC):
        terms = candidate.terms
        for value in (terms.earliness, terms.path_coverage, terms.corroboration, terms.counter_evidence):
            assert 0 <= value <= 1
    if evidence and rank(evidence, SPEC):
        assert rank(evidence, SPEC)[0].propagated_from is None, "somebody has to be the origin"
