"""Observations written by hand, for tests that start where the telemetry ends."""

from __future__ import annotations

from typing import Any

from sre_agent.domain.observation import Observation
from sre_agent.domain.windows import WindowSpec

SPEC = WindowSpec(onset=1_700_000_040)


def obs(
    source: str,
    signal: str,
    service: str | None,
    verdict: str,
    *,
    peer: str | None = None,
    at: int = 0,
    until: int | None = None,
    partial: bool = False,
    **data: Any,
) -> Observation:
    """One claim. ``at`` and ``until`` are minutes after the alert."""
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
        last=None if until is None else SPEC.onset + until * 60,
        summary=f"{signal} of {service} is {verdict}",
        sample_size=100,
        partial=partial,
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


def change(service: str, at: float, kind: str = "deploy", *, version: str | None = None) -> Observation:
    """A recorded change, ``at`` minutes after the alert (negative for before)."""
    when = SPEC.onset + int(at * 60)
    return obs("change", kind, service, "context", at=0).model_copy(
        update={
            "source_event_id": f"{kind}:>{service}#{when}",
            "first": when,
            "data": {"change_id": f"c{when}", "version": version, "at": when, "summary": "release 14"},
            "sample_size": 1,
        }
    )


def numbered(observations: list[Observation]) -> tuple[Observation, ...]:
    """The same observations as storage returns them, each with an evidence id."""
    return tuple(o.model_copy(update={"evidence_id": f"ev_{i:04d}"}) for i, o in enumerate(observations, 1))
