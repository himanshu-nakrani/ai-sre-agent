"""SPEC §11.1: the agent sees telemetry and nothing that gives the answer away."""

import json
import traceback
import zipfile
from pathlib import Path

import polars as pl
import pytest

from sre_agent.evals.export import (
    ExportError,
    LeakError,
    alert_onset,
    canonical_logs,
    canonical_metrics,
    canonical_spans,
    export_split,
)
from sre_agent.evals.guard import Guard, LockedSplitError
from sre_agent.evals.split import FAULTS, all_cases, cases
from sre_agent.telemetry.records import LOGS, METRICS, SPANS
from tests.evals import archive

US = 1_000_000


@pytest.fixture(scope="module")
def exported(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("export")
    export_split(
        archive.build(root / "RE2-OB.zip"), root / "data", "dev", guard=Guard(root), expected_md5=None
    )
    return root / "data"


def test_every_dev_case_is_exported_with_its_key_sealed_elsewhere(exported: Path) -> None:
    ids = {c.case_id for c in cases("dev")}
    assert {p.name for p in (exported / "blind" / "dev").iterdir()} == ids
    key = json.loads((exported / "sealed" / "dev.json").read_text())
    assert set(key["cases"]) == ids
    assert all(entry["service"] and entry["fault"] for entry in key["cases"].values())
    assert (exported / "sealed" / "dev.json").stat().st_mode & 0o077 == 0


def test_no_blind_file_names_the_fault_the_archive_path_or_the_injection_time(exported: Path) -> None:
    for ref in cases("dev"):
        folder = exported / "blind" / "dev" / ref.case_id
        assert sorted(p.name for p in folder.iterdir()) == [
            "case.json",
            "logs.parquet",
            "metrics.parquet",
            "spans.parquet",
        ]
        case = (folder / "case.json").read_text()
        for word in (ref.archive_dir, f"{ref.service}_{ref.fault}", "inject", str(archive.INJECT), "dev"):
            assert word not in case
        alert = json.loads(case)["alert"]
        assert not any(fault in json.dumps(alert) for fault in FAULTS)


def test_no_text_in_the_telemetry_names_the_fault_or_the_injection_time(exported: Path) -> None:
    for ref in cases("dev"):
        words = [ref.archive_dir, f"{ref.service}_{ref.fault}", str(archive.INJECT)]
        for file in (exported / "blind" / "dev" / ref.case_id).glob("*.parquet"):
            for column in pl.read_parquet(file).select(pl.col(pl.String)):
                assert not column.str.contains_any(words).any(), (file.name, column.name)


def test_the_alert_is_the_same_for_every_case_except_when_it_fired(exported: Path) -> None:
    alerts = []
    for folder in (exported / "blind" / "dev").iterdir():
        case = json.loads((folder / "case.json").read_text())
        assert case["environment"] == f"replay-{folder.name}"
        onset = case["alert"].pop("onset")
        assert 30 <= onset - archive.INJECT <= 120
        alerts.append(json.dumps([case["alert"], case["services"], case["telemetry"]], sort_keys=True))
    assert len(set(alerts)) == 1


def test_the_onset_rule_is_registered() -> None:
    # 30 to 120 seconds late, derived from the opaque id alone (docs/DECISIONS.md §1.3).
    delays = {alert_onset(c.case_id, 0) for c in all_cases()}
    assert min(delays) >= 30
    assert max(delays) <= 120
    assert len(delays) > 30
    assert alert_onset("case_x", 100) - 100 == alert_onset("case_x", 0)


def test_exporting_twice_gives_the_same_alerts_and_keys(tmp_path: Path) -> None:
    source = archive.build(tmp_path / "a.zip")
    for name in ("one", "two"):
        export_split(source, tmp_path / name, "dev", guard=Guard(tmp_path), expected_md5=None)
    files = [p.relative_to(tmp_path / "one") for p in (tmp_path / "one").rglob("*.json")]
    assert len(files) == 31
    for file in files:
        assert (tmp_path / "one" / file).read_bytes() == (tmp_path / "two" / file).read_bytes()


def test_locked_cases_cannot_be_exported_without_a_freeze(tmp_path: Path) -> None:
    source = archive.build(tmp_path / "a.zip", refs=[])
    with pytest.raises(LockedSplitError):
        export_split(source, tmp_path / "out", "locked", guard=Guard(tmp_path), expected_md5=None)
    assert not (tmp_path / "out").exists()


def test_an_unexpected_archive_is_refused(tmp_path: Path) -> None:
    source = archive.build(tmp_path / "a.zip", refs=[])
    with pytest.raises(ValueError, match="md5"):
        export_split(source, tmp_path / "out", "dev", guard=Guard(tmp_path))


def test_telemetry_that_names_the_experiment_stops_the_export(tmp_path: Path) -> None:
    ref = cases("dev")[0]
    leak = f"0,{archive.INJECT}000000000,frontend,running {ref.service}_{ref.fault} now,info,,,1\n"
    source = archive.build(tmp_path / "a.zip", log_extra=leak)
    with pytest.raises(LeakError):
        export_split(source, tmp_path / "out", "dev", guard=Guard(tmp_path), expected_md5=None)


def rebuilt(source: Path, changes: dict[str, str | None]) -> Path:
    """The same archive with some members replaced, or left out."""
    changed = source.with_name("changed.zip")
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(changed, "w") as new:
        for name in old.namelist():
            if (text := changes.get(name, old.read(name).decode())) is not None:
                new.writestr(name, text)
    return changed


def test_a_file_that_cannot_be_read_is_named_without_giving_the_answer_away(tmp_path: Path) -> None:
    """All of them at once, so nobody has to export sixty cases again for each one."""
    source = archive.build(tmp_path / "a.zip", refs=cases("dev"))
    absent, narrow, undated, odd = cases("dev")[:4]
    changed = rebuilt(
        source,
        {
            f"{absent.archive_dir}/traces.csv": None,
            f"{narrow.archive_dir}/logs.csv": "time,timestamp\n0,1\n",
            f"{undated.archive_dir}/inject_time.txt": "soon",
            f"{odd.archive_dir}/traces.csv": archive.TRACES.format(ms=1, us=1).replace("14.0", "UNAVAILABLE"),
        },
    )
    with pytest.raises(ExportError) as caught:
        export_split(changed, tmp_path / "out", "dev", guard=Guard(tmp_path), expected_md5=None)
    said = "".join(traceback.format_exception(caught.value))
    for ref, file in (
        (absent, "traces.csv"),
        (narrow, "logs.csv"),
        (undated, "inject_time.txt"),
        (odd, "traces.csv"),
    ):
        assert f"{ref.case_id} {file}" in said
    for ref in all_cases():
        assert ref.archive_dir not in said
        assert f"{ref.service}_{ref.fault}" not in said
    assert not (tmp_path / "out" / "sealed").exists()


def test_a_locked_export_says_what_it_covers_and_which_code_made_it(tmp_path: Path, repo: Path) -> None:
    guard = Guard(repo)
    guard.freeze("v1", models={})
    source = archive.build(tmp_path / "a.zip", refs=cases("locked"))
    ids = export_split(source, tmp_path / "out", "locked", guard=guard, expected_md5=None)
    said = json.loads((tmp_path / "out" / "blind" / "locked.json").read_text())
    assert said == {"cases": ids, "fingerprint": guard.fingerprint()}
    assert len(ids) == 60


def test_a_locked_export_that_stops_half_way_does_not_say_that_it_is_done(tmp_path: Path, repo: Path) -> None:
    guard = Guard(repo)
    guard.freeze("v1", models={})
    refs = cases("locked")
    source = archive.build(tmp_path / "a.zip", refs=refs)
    broken = rebuilt(source, {f"{refs[-1].archive_dir}/logs.csv": None})
    with pytest.raises(ExportError):
        export_split(broken, tmp_path / "out", "locked", guard=guard, expected_md5=None)
    assert not (tmp_path / "out" / "blind" / "locked.json").exists()


# --- one canonical shape -----------------------------------------------------


def test_metrics_are_converted_to_canonical_units() -> None:
    raw = pl.read_csv(archive.METRICS.format(a=100, b=101).encode(), infer_schema_length=None)
    frame = canonical_metrics(raw)
    assert frame.schema == METRICS
    found = {(r["ts"], r["service"], r["signal"]): r["value"] for r in frame.to_dicts()}
    assert found[100, "frontend", "cpu"] == 10.5
    assert found[100, "frontend", "latency"] == 50.0, "seconds become milliseconds, p90 only"
    assert found[100, "frontend", "error_rate"] == 0.25, "errors are divided by requests"
    assert found[100, "frontend", "request_rate"] == 20


def test_absent_metrics_stay_absent() -> None:
    raw = pl.read_csv(archive.METRICS.format(a=100, b=101).encode(), infer_schema_length=None)
    frame = canonical_metrics(raw)
    signals = set(frame.filter(pl.col("service") == "checkoutservice")["signal"])
    assert signals == {"cpu", "request_rate"}, "no error column means unknown, not zero"
    assert frame.filter((pl.col("ts") == 101) & (pl.col("signal") == "error_rate")).is_empty()
    assert set(frame["service"]) == {"frontend", "checkoutservice", "redis"}, "sidecars are not services"
    assert set(frame["ts"]) == {100, 101}, "the empty trailing row is dropped"


def test_span_kinds_and_peers_are_derived_from_structure() -> None:
    raw = pl.read_csv(
        archive.TRACES.format(ms=1000, us=US).encode(),
        infer_schema_length=None,
        schema_overrides={"traceID": pl.String},
    )
    frame = canonical_spans(raw)
    assert frame.schema == SPANS
    by_id = {r["span_id"]: r for r in frame.to_dicts()}
    assert by_id["root"]["kind"] == "server"
    assert by_id["root"]["service"] == "frontend", "metrics, logs and traces agree on names"
    assert by_id["root"]["error"] is None, "no status is unknown, not success"
    assert (by_id["call"]["kind"], by_id["call"]["peer_service"]) == ("client", "productcatalogservice")
    assert (by_id["serve"]["kind"], by_id["serve"]["peer_service"]) == ("server", None)
    assert (by_id["lone"]["kind"], by_id["lone"]["peer_service"]) == ("client", "currencyservice")
    assert (by_id["lone"]["error"], by_id["lone"]["status_code"]) == (True, "14")
    assert by_id["inner"]["kind"] == "internal"


@pytest.mark.parametrize("status", ["UNAVAILABLE", "NaN", "14.5"])
def test_a_status_that_is_not_a_code_is_refused_and_not_taken_for_unknown(status: str) -> None:
    """Read as unknown, it would turn calls that failed into calls nobody can judge."""
    raw = pl.read_csv(
        archive.TRACES.format(ms=1000, us=US).replace("14.0", status).encode(),
        infer_schema_length=None,
        schema_overrides={"traceID": pl.String, "statusCode": pl.String},
    )
    with pytest.raises(pl.exceptions.PolarsError):
        canonical_spans(raw)


def test_log_error_text_is_kept_with_its_line() -> None:
    raw = pl.read_csv(archive.LOGS.format(ns=1_000_000_000).encode(), infer_schema_length=None)
    frame = canonical_logs(raw)
    assert frame.schema == LOGS
    assert set(frame["service"]) == {"frontend", "redis"}
    [line] = frame.filter(pl.col("service") == "frontend").to_dicts()
    assert line["message"] == "request error: rpc error: code = Unavailable"
    assert line["ts_us"] == US
