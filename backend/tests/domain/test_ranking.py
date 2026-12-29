"""SPEC §8.2: four terms, computed in code, that find the first failing service and not its victims."""

import random

import pytest
from hypothesis import given
from hypothesis import strategies as st

from sre_agent.domain.observation import Observation
from sre_agent.domain.ranking import WEIGHTS, Candidate, rank
from sre_agent.domain.windows import WindowSpec

SPEC = WindowSpec(onset=1_700_000_040)


def obs(
    source: str, signal: str, service: str, verdict: str, *, peer: str | None = None, at: int = 0, **data
):  # type: ignore[no-untyped-def]
    return Observation(
        source=source,  # type: ignore[arg-type]
        source_event_id=f"{source}:{signal}:{peer}>{service}",
        service=service,
        peer=peer,
        signal=signal,
        verdict=verdict,  # type: ignore[arg-type]
        window_start=SPEC.start,
        window_end=SPEC.end,
        first=SPEC.onset + at * 60 if verdict == "deviating" else None,
        last=None,
        summary=f"{signal} of {service} is {verdict}",
        sample_size=100,
        partial=False,
        data=data,
    )


def metric(service: str, bad: tuple[str, ...] = (), at: int = 0) -> list[Observation]:
    signals = ("latency", "cpu", "memory", "sockets")
    return [
        obs("metric", s, service, "deviating" if s in bad else "healthy", at=at, ratio=3.0) for s in signals
    ]


def edge(caller: str, callee: str, bad: bool = False, signal: str = "call_latency") -> Observation:
    return obs(
        "trace", signal, callee, "deviating" if bad else "healthy", peer=caller, failure_kind="application"
    )


def top(candidates: list[Candidate]) -> str:
    return candidates[0].service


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


def test_weights_are_the_registered_ones_and_sum_to_one() -> None:
    total = WEIGHTS.earliness + WEIGHTS.path_coverage + WEIGHTS.corroboration + WEIGHTS.counter_evidence
    assert total == pytest.approx(1)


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


def test_a_dependency_log_line_never_corroborates_its_writer() -> None:
    base = [obs("trace", "call_errors", "email", "deviating", peer="checkout"), edge("checkout", "cart")]
    with_log = [*base, obs("log", "dependency_logs", "checkout", "deviating")]
    before = {c.service: c.terms.corroboration for c in rank(base, SPEC)}
    after = {c.service: c.terms.corroboration for c in rank(with_log, SPEC)}
    assert before == after


def test_a_change_adds_nothing_to_any_score() -> None:
    change = obs("change", "deploy", "cart", "context")
    before = {c.service: c.score for c in rank(SLOW_CALLER_NETWORK, SPEC)}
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
            st.integers(0, 9),
        ),
        max_size=30,
    )
)
def test_every_term_stays_between_zero_and_one(rows: list[tuple[str, str, str | None, str, int]]) -> None:
    signal = {"metric": "latency", "trace": "call_errors", "log": "error_logs"}
    evidence = [
        obs(src, signal[src] if peer or src != "trace" else "own_errors", svc, verdict, peer=peer, at=at)
        for src, svc, peer, verdict, at in rows
        if peer != svc
    ]
    for candidate in rank(evidence, SPEC):
        terms = candidate.terms
        for value in (terms.earliness, terms.path_coverage, terms.corroboration, terms.counter_evidence):
            assert 0 <= value <= 1
