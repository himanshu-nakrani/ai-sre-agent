"""Writes replay case folders by hand, in the layout the exporter produces."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import polars as pl

from tests.builders import BASE

ONSET = BASE + 30 * 60
SERVICES = [
    {"name": "web", "aliases": ["storefront"]},
    {"name": "cart"},
    {"name": "payment", "addresses": ["payment:50051"]},
]


def write_case(
    folder: Path,
    *,
    metrics: pl.DataFrame | None = None,
    spans: pl.DataFrame | None = None,
    logs: pl.DataFrame | None = None,
    changes: pl.DataFrame | None = None,
    coverage: str = "not_recorded",
    services: list[dict[str, Any]] | None = None,
) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    frames = {"metrics": metrics, "spans": spans, "logs": logs, "changes": changes}
    for name, frame in frames.items():
        if frame is not None:
            frame.write_parquet(folder / f"{name}.parquet")
    case = {
        "environment": f"replay-{folder.name}",
        "alert": {
            "fingerprint": "f",
            "service": "web",
            "affected_route": "POST /checkout",
            "severity": "high",
            "window_seconds": 600,
            "onset": ONSET,
        },
        "services": SERVICES if services is None else services,
        "telemetry": {"metric_resolution_s": 10, "latency_stat": "p90", "change_coverage": coverage},
    }
    (folder / "case.json").write_text(json.dumps(case))
    return folder
