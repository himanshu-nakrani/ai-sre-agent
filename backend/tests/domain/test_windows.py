"""SPEC §8.1: baseline versus incident window, sustained deviations, honest sample sizes."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from sre_agent.domain.windows import MARGINS, Comparison, Margin, WindowSpec, compare

ONSET = 1_700_000_040
SPEC = WindowSpec(onset=ONSET)
MARGIN = Margin(relative=0.5, absolute=5.0)
FLAT = [10.0] * 30
HIGH = 40.0


def run(incident: list[float | None], baseline: list[float | None] | None = None, **kw: object) -> Comparison:
    values = [*(FLAT if baseline is None else baseline), *incident]
    samples = kw.pop("samples", None) or [60 if v is not None else 0 for v in values]
    return compare(values, samples, SPEC, kw.pop("margin", MARGIN), min_samples=30)  # type: ignore[arg-type]


def test_window_is_thirty_minutes_before_and_ten_after_the_onset() -> None:
    assert SPEC.start == ONSET - 30 * 60
    assert SPEC.end == ONSET + 10 * 60
    assert SPEC.buckets == 40
    assert SPEC.index(ONSET) == 0
    assert SPEC.index(ONSET - 1) == -1
    assert SPEC.index(ONSET + 119) == 1


def test_three_consecutive_exceedances_are_sustained() -> None:
    result = run([10, 10, HIGH, HIGH, HIGH, 10, 10, 10, 10, 10])
    assert result.verdict == "deviating"
    assert result.first == ONSET + 2 * 60
    assert result.last == ONSET + 5 * 60, "end of the last abnormal bucket, because the signal recovered"
    assert result.run == 3


def test_two_consecutive_exceedances_are_not_sustained() -> None:
    result = run([10, HIGH, HIGH, 10, HIGH, HIGH, 10, 10, 10, 10])
    assert result.verdict == "healthy"
    assert result.first is None


def test_a_deviation_still_running_at_the_end_has_no_end() -> None:
    result = run([10, 10, 10, 10, 10, HIGH, HIGH, HIGH, HIGH, HIGH])
    assert result.first == ONSET + 5 * 60
    assert result.last is None


def test_the_run_reaches_back_before_a_late_alert() -> None:
    result = run([HIGH] * 10, baseline=[10.0] * 28 + [HIGH, HIGH])
    assert result.first == ONSET - 2 * 60


def test_a_run_that_ended_before_the_incident_window_does_not_count() -> None:
    result = run([10.0] * 10, baseline=[10.0] * 20 + [HIGH] * 5 + [10.0] * 5)
    assert result.verdict == "healthy"


def test_both_the_relative_margin_and_the_absolute_floor_must_be_exceeded() -> None:
    small = run([1.9] * 10, baseline=[1.0] * 30)  # +90%, but only +0.9
    assert small.verdict == "healthy"
    slight = run([110.0] * 10, baseline=[100.0] * 30)  # +10, but only +10%
    assert slight.verdict == "healthy"


def test_an_unusable_bucket_breaks_a_run() -> None:
    result = run([HIGH, HIGH, None, HIGH, HIGH, None, 10, 10, 10, 10])
    assert result.verdict == "healthy"
    assert result.partial


def test_a_bucket_with_too_few_samples_is_unusable() -> None:
    values = [*FLAT, *[HIGH] * 10]
    samples = [60] * 30 + [60, 60, 5, 60, 60, 5, 60, 60, 5, 60]
    result = compare(values, samples, SPEC, MARGIN, min_samples=30)
    assert result.verdict == "healthy"
    assert result.incident_buckets == 7
    assert "3 of 10 incident buckets had too few samples" in result.notes


def test_a_zero_baseline_deviates_without_dividing_by_it() -> None:
    result = run([1e10] * 10, baseline=[0.0] * 30, margin=MARGINS["disk_io"])
    assert result.verdict == "deviating"
    assert result.baseline == 0
    assert result.ratio is None


def test_a_short_baseline_is_partial_and_says_how_short() -> None:
    result = run([HIGH] * 10, baseline=[None] * 16 + [10.0] * 14)
    assert result.verdict == "deviating"
    assert result.partial
    assert result.baseline_buckets == 14
    assert "baseline covers 14 of 30 buckets" in result.notes


def test_too_little_data_supports_no_claim_either_way() -> None:
    no_baseline = run([HIGH] * 10, baseline=[None] * 26 + [10.0] * 4)
    assert no_baseline.verdict == "insufficient"
    no_incident = run([10.0, 10.0] + [None] * 8)
    assert no_incident.verdict == "insufficient", "two buckets cannot show the service is healthy"


def test_a_sustained_run_counts_even_when_the_window_is_cut_short() -> None:
    result = run([HIGH, HIGH] + [None] * 8, baseline=[10.0] * 29 + [HIGH])
    assert result.verdict == "deviating"
    assert result.first == ONSET - 60
    assert result.partial


def test_every_aggregate_records_its_sample_size() -> None:
    result = run([10.0] * 10)
    assert result.samples == 40 * 60


def test_misaligned_input_is_rejected() -> None:
    with pytest.raises(ValueError, match="40 buckets"):
        compare([1.0], [1], SPEC, MARGIN, min_samples=1)


def test_a_fresh_alert_is_judged_on_its_newest_buckets() -> None:
    result = run([None] * 10, baseline=[10.0] * 26 + [HIGH] * 4)
    assert result.verdict == "deviating", "no full minute has passed since the alert, but the rise is visible"
    assert result.first == ONSET - 4 * 60
    assert result.partial


@given(level=st.floats(0, 1e12), drop=st.floats(0, 1))
def test_flat_and_falling_series_never_deviate(level: float, drop: float) -> None:
    values: list[float | None] = [*[level] * 30, *[level * drop] * 10]
    for margin in MARGINS.values():
        assert compare(values, [60] * 40, SPEC, margin, min_samples=30).verdict == "healthy"
