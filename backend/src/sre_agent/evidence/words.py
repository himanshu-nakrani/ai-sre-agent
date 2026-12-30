"""How numbers and times are written, everywhere a person or a model reads them."""

from __future__ import annotations

import re
from datetime import UTC, datetime

MAX_EXAMPLE = 160
_NAME = re.compile(r'(?:[A-Z]{1,10} )?[^\s"]{1,100}')  # an address, a version, `POST /checkout`


def signal_name(signal: str, stat: str = "") -> str:
    words = {
        "error_rate": "error rate",
        "latency": f"latency {stat}".strip(),
        "cpu": "CPU",
        "memory": "memory",
        "disk_io": "disk I/O",
        "sockets": "open sockets",
        "request_rate": "traffic",
        "own_errors": "own errors",
        "own_latency": "own processing time",
        "own_spans": "own requests",
        "call_errors": "failures",
        "call_latency": "call time",
        "error_logs": "own error lines",
        "dependency_logs": "reported failures",
    }
    return words.get(signal, signal)


def clock(ts: int | None) -> str:
    return "an unknown time" if ts is None else datetime.fromtimestamp(ts, UTC).strftime("%H:%M:%SZ")


def duration(seconds: int) -> str:
    minutes = round(seconds / 60)
    return f"{minutes} min" if minutes < 100 else f"{seconds / 3600:.3g} h"


def relative(at: int, onset: int) -> str:
    if abs(onset - at) < 30:
        return "at the time of"
    return f"{duration(abs(onset - at))} {'before' if at < onset else 'after'}"


def percent(value: float | None) -> str:
    return "unknown" if value is None else f"{value * 100:.3g}%"


def quantity(value: float | None, unit: str) -> str:
    if value is None:
        return "unknown"
    if unit.startswith("fraction of"):
        return percent(value)
    if unit.startswith("%"):
        return f"{value:.3g}{unit}"
    if unit.startswith("bytes"):
        rate = unit.removeprefix("bytes")
        for size, name in ((1e9, "GB"), (1e6, "MB"), (1e3, "kB")):
            if value >= size:
                return f"{value / size:.3g} {name}{rate}"
        return f"{value:.3g} B{rate}"
    number = f"{value:.3g}" if value < 1000 else f"{value:,.0f}"
    return number if unit == "open sockets" else f"{number} {unit}"


def quoted(text: str | None) -> str:
    """Somebody else's words, marked as theirs. Whoever wrote them cannot end the quote or hide part of it."""
    shown = " ".join("".join(c if c.isprintable() else " " for c in text or "").replace('"', "'").split())
    return f'"{shown if len(shown) <= MAX_EXAMPLE else shown[: MAX_EXAMPLE - 1] + "…"}"'


def named(name: str) -> str:
    """A name out of telemetry, in quotes unless it can only be read as a name."""
    return name if _NAME.fullmatch(name) and name.isprintable() else quoted(name)
