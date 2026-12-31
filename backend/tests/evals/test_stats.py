"""Statistical conventions from SPEC §11.5, checked against hand-computed values."""

import math

import pytest
from hypothesis import given
from hypothesis import strategies as st

from sre_agent.evals import stats


def test_wilson_interval_matches_hand_computation_for_the_gate():
    # 42/60, z = 1.959964: centre 0.687966, half-width 0.113053
    lo, hi = stats.wilson(42, 60)
    assert lo == pytest.approx(0.5749, abs=1e-4)
    assert hi == pytest.approx(0.8010, abs=1e-4)


def test_wilson_interval_at_zero_successes_is_not_degenerate():
    lo, hi = stats.wilson(0, 20)
    assert lo == 0.0
    assert hi == pytest.approx(3.841459 / 23.841459, abs=1e-5)


@given(n=st.integers(1, 400), data=st.data())
def test_wilson_interval_always_contains_the_point_estimate(n, data):
    k = data.draw(st.integers(0, n))
    lo, hi = stats.wilson(k, n)
    assert 0.0 <= lo <= k / n + 1e-12
    assert k / n - 1e-12 <= hi <= 1.0


def test_wilson_rejects_impossible_counts():
    for k, n in ((1, 0), (-1, 5), (6, 5)):
        with pytest.raises(ValueError):
            stats.wilson(k, n)


@pytest.mark.parametrize(("n", "rank"), [(1, 1), (19, 19), (20, 19), (21, 20), (60, 57), (100, 95)])
def test_p95_uses_the_ceil_rank_convention(n, rank):
    values = [float(i) for i in range(n, 0, -1)]  # deliberately unsorted
    assert stats.p95(values) == float(rank)


def test_p95_of_nothing_is_an_error_not_zero():
    with pytest.raises(ValueError):
        stats.p95([])


def test_mcnemar_exact_two_sided():
    # 10 discordant one way, 2 the other: 2 * (1 + 12 + 66) / 2**12
    assert stats.mcnemar_exact(10, 2) == pytest.approx(158 / 4096)
    assert stats.mcnemar_exact(2, 10) == pytest.approx(158 / 4096)
    assert stats.mcnemar_exact(0, 0) == 1.0
    assert stats.mcnemar_exact(3, 3) == 1.0


def test_paired_bootstrap_is_seeded_and_reproducible():
    a = [1, 1, 1, 0, 1, 1, 0, 1, 1, 1]
    b = [1, 0, 1, 0, 0, 1, 0, 1, 0, 1]
    first = stats.paired_bootstrap(a, b)
    assert first == stats.paired_bootstrap(a, b)
    assert first.difference == pytest.approx(0.3)
    assert first.low <= 0.3 <= first.high
    assert first.resamples == 2000


def test_paired_bootstrap_of_identical_arms_is_exactly_zero():
    r = stats.paired_bootstrap([1, 0, 1, 1], [1, 0, 1, 1])
    assert (r.difference, r.low, r.high) == (0.0, 0.0, 0.0)


def test_paired_bootstrap_resamples_whole_clusters():
    # Three repeats of one fault are not three independent facts: with a single cluster there is
    # nothing to resample, so the interval must collapse instead of pretending to n = 3.
    r = stats.paired_bootstrap([1, 1, 0], [0, 1, 0], clusters=["g1", "g1", "g1"])
    assert r.low == r.high == pytest.approx(1 / 3)


def test_paired_bootstrap_cluster_draw_uses_the_resampled_case_count():
    # Seed 4 draws the three-case cluster twice: six differences over six resampled cases, not
    # over the original four cases. The point estimate remains the original 3/4.
    r = stats.paired_bootstrap(
        [1, 1, 1, 0],
        [0, 0, 0, 0],
        clusters=["g1", "g1", "g1", "g2"],
        resamples=1,
        seed=4,
    )
    assert r.difference == pytest.approx(3 / 4)
    assert r.low == r.high == 1.0


def test_paired_bootstrap_requires_matched_cases():
    with pytest.raises(ValueError, match="same cases"):
        stats.paired_bootstrap([1, 0], [1])


def test_cost_per_success_is_undefined_without_successes():
    assert stats.cost_per_success(1.5, 3) == pytest.approx(0.5)
    assert math.isinf(stats.cost_per_success(1.5, 0))
