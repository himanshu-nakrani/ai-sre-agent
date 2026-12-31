"""SPEC §8.1: baseline versus incident window, sustained deviations, honest sample sizes."""

import re
from pathlib import Path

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
    samples = [60 if v is not None else 0 for v in values]
    margin, until = kw.pop("margin", MARGIN), kw.pop("until", None)
    return compare(values, samples, SPEC, margin, min_samples=30, until=until)  # type: ignore[arg-type]


def test_the_margins_are_the_ones_that_were_registered() -> None:
    """The table in the decisions was written down before anything was scored."""
    decisions = (Path(__file__).parents[3] / "docs/DECISIONS.md").read_text()
    table = decisions.split("| Signal | Relative | Absolute floor | Unit |")[1].split("\n\n")[0]
    rows = [[cell.strip() for cell in line.split("|")[1:4]] for line in table.splitlines()[2:]]
    names = {"disk I/O": "disk_io", "error log lines": "error_logs", "error rate": "error_rate"}
    registered = {
        names.get(name, name): Margin(float(relative), float(floor.replace(",", "")))
        for name, relative, floor in ([re.sub(r" \(.*", "", row[0]), *row[1:]] for row in rows)
    }
    assert registered == dict(MARGINS)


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


def test_a_late_spike_does_not_bring_a_deviation_back() -> None:
    for late in ([HIGH], [HIGH, HIGH], [HIGH, 10], [HIGH, 10, 10, 10]):
        result = run([HIGH, HIGH, HIGH, *[10.0] * (7 - len(late)), *late])
        assert result.last == ONSET + 3 * 60, (
            "three normal minutes went by, and what follows is not sustained"
        )
        assert result.abnormal == 3 + late.count(HIGH), "the spike is still counted"


def test_a_short_dip_does_not_end_a_deviation() -> None:
    ended = run([HIGH, HIGH, HIGH, 10, 10, HIGH, 10, 10, 10, 10])
    assert ended.last == ONSET + 6 * 60
    running = run([HIGH, HIGH, HIGH, 10, 10, HIGH, 10, 10, HIGH, HIGH])
    assert running.last is None


def test_a_deviation_that_returns_and_stays_is_one_and_not_over() -> None:
    result = run([HIGH, HIGH, HIGH, 10, 10, 10, 10, 60, 60, 60])
    assert result.first == ONSET
    assert result.last is None
    assert result.incident == 50, "the median of both parts"


def test_minutes_without_data_do_not_show_a_recovery() -> None:
    result = run([HIGH, HIGH, HIGH, None, None, None, None, HIGH, 10, 10])
    assert result.last == ONSET + 8 * 60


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
    result = run([HIGH, HIGH, None, 10, 10, 10, 10, 10, 10, 10])
    assert result.verdict == "healthy"
    assert result.partial


def test_a_fault_seen_through_gaps_is_not_called_healthy() -> None:
    """Every minute that was measured is bad. There is no unbroken run, and no reason to clear it either."""
    result = run([HIGH, HIGH, None, HIGH, HIGH, None, HIGH, HIGH, None, HIGH])
    assert result.verdict == "insufficient"
    half = run([HIGH, HIGH, None, HIGH, HIGH, None, 10, 10, 10, 10])
    assert half.verdict == "insufficient"


def test_a_rise_in_the_newest_bucket_may_be_the_start_of_something() -> None:
    assert run([10, 10, 10, 10, 10, 10, 10, 10, HIGH, HIGH]).verdict == "insufficient"
    assert run([10, 10, 10, 10, 10, 10, 10, 10, HIGH, 10]).verdict == "healthy"


def test_a_bucket_with_too_few_samples_is_unusable() -> None:
    values = [*FLAT, *[HIGH] * 10]
    samples = [60] * 30 + [60, 60, 5, 60, 60, 5, 60, 60, 5, 60]
    result = compare(values, samples, SPEC, MARGIN, min_samples=30, until=SPEC.end)
    assert result.verdict == "insufficient"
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
    with_a_gap = run([10.0, None, 10.0] + [None] * 7)
    assert with_a_gap.verdict == "insufficient", "that is not three minutes in a row"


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
        compare([1.0], [1], SPEC, MARGIN, min_samples=1, until=None)


def test_a_fresh_alert_is_judged_on_its_newest_buckets() -> None:
    result = run([None] * 10, baseline=[10.0] * 26 + [HIGH] * 4)
    assert result.verdict == "deviating", "no full minute has passed since the alert, but the rise is visible"
    assert result.first == ONSET - 4 * 60
    assert result.partial


def test_a_fresh_alert_also_shows_what_is_normal_so_far() -> None:
    """If only deviations could be seen early on, whoever has the most signals would look the guiltiest."""
    two_minutes_in = run([10.0, 10.0] + [None] * 8)
    assert (two_minutes_in.verdict, two_minutes_in.partial) == ("healthy", True)
    at_once = run([None] * 10, baseline=[*[10.0] * 27, 11.0, 12.0, 13.0])
    assert (at_once.verdict, at_once.incident, at_once.partial) == ("healthy", 12.0, True)
    just_rising = run([HIGH] + [None] * 9)
    assert just_rising.verdict == "insufficient", "one bad minute decides nothing"


def test_a_series_that_fell_silent_is_not_healthy() -> None:
    """The source went on and this series did not, so nobody knows how it is. That is not a fresh alert."""
    for gone_after in (0, 1, 2):
        incident = [10.0] * gone_after + [None] * (10 - gone_after)
        assert run(incident, until=ONSET + 179).verdict == "healthy", "the source has no third minute either"
        assert run(incident, until=ONSET + 180).verdict == "insufficient"
    into_silence = run([None] * 10, baseline=[10.0] * 26 + [HIGH] * 4, until=SPEC.end)
    assert into_silence.verdict == "deviating", "it was seen to rise before it fell silent"


@pytest.mark.parametrize("newest", [10.0, HIGH])
def test_data_that_ended_long_before_the_alert_says_nothing_about_it(newest: float) -> None:
    late = run([None] * 10, baseline=[*[10.0] * 24, *[newest] * 4, None, None])
    assert late.verdict != "insufficient", "some sources need a few minutes to show the newest data"
    ended = run([None] * 10, baseline=[*[10.0] * 22, *[newest] * 4, None, None, None, None])
    assert ended.verdict == "insufficient"


@given(level=st.floats(0, 1e12), drop=st.floats(0, 1))
def test_flat_and_falling_series_never_deviate(level: float, drop: float) -> None:
    values: list[float | None] = [*[level] * 30, *[level * drop] * 10]
    for margin in MARGINS.values():
        assert compare(values, [60] * 40, SPEC, margin, min_samples=30, until=SPEC.end).verdict == "healthy"
