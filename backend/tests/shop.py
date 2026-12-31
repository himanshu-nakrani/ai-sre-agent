"""Forty minutes of a small shop, written as a case folder: web calls cart and payment.

The two payment faults look alike from the storefront, which is the point of them (SPEC §3.2): in one, payment
answers with errors; in the other, calls never reach it. In the third, payment asks a card network that is no
service of the shop, and gets errors.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from tests.builders import BASE, log, logs, metrics, span, spans
from tests.telemetry.cases import ONSET, write_case

Fault = Literal["payment_errors", "payment_unreachable", "card_network"]
CARD_NETWORK = "cards.example.com"

PER_MINUTE = 12
FAULT_AT = ONSET - BASE - 120  # two minutes before the alert, as alerts are late


def write_shop(folder: Path, fault: Fault | None = "payment_errors", **options: Any) -> Path:
    rows: list[dict[str, Any]] = []
    lines: list[dict[str, Any]] = []
    for n in range(40 * PER_MINUTE):
        at = n * 60 / PER_MINUTE
        broken = fault if at >= FAULT_AT else None
        rows += _request(f"t{n}", at, broken)
        if fault == "card_network":
            rows.append(_asks_the_card_network(f"t{n}", at, broken is not None))
        lines.append(log("web", f"order {n} received", at=at))
        if broken != "payment_unreachable":
            lines.append(log("payment", "charge request received", at=at))
        if broken in ("payment_errors", "card_network"):
            lines.append(log("payment", f"charge {n} failed: invalid token", at=at, level="error"))
    levels = {"cpu": 5.0, "memory": 50e6, "latency": 20.0}
    points = [
        (t, service, signal, level)
        for t in range(0, 40 * 60, 20)
        for service in ("web", "cart", "payment")
        for signal, level in levels.items()
    ]
    return write_case(folder, metrics=metrics(*points), spans=spans(*rows), logs=logs(*lines), **options)


def _request(trace: str, at: float, fault: Fault | None) -> list[dict[str, Any]]:
    failed = fault is not None
    said = "connection refused" if fault == "payment_unreachable" else "Invalid token"
    rows = [
        span(trace, "web", "web", at=at, ms=40, error=failed, route="POST /checkout"),
        span(trace, "to-cart", "web", parent="web", kind="client", peer="cart", at=at, ms=6),
        span(trace, "cart", "cart", parent="to-cart", at=at, ms=5),
        span(
            trace,
            "to-payment",
            "web",
            parent="web",
            kind="client",
            peer="payment",
            at=at + 0.01,
            ms=12,
            error=failed,
            code={"payment_unreachable": "14", None: None}.get(fault, "2"),
            message=said if failed else None,
            address="nowhere:50051" if fault == "payment_unreachable" else "payment:50051",
        ),
    ]
    if fault != "payment_unreachable":
        rows.append(
            span(
                trace,
                "payment",
                "payment",
                parent="to-payment",
                at=at + 0.01,
                ms=10,
                error=failed,
                message=said if failed else None,
            )
        )
    return rows


def _asks_the_card_network(trace: str, at: float, failed: bool) -> dict[str, Any]:
    """The source believes that the host is a service, as a tracing library does that finds a peer's name."""
    return span(
        trace,
        "to-network",
        "payment",
        parent="payment",
        kind="client",
        peer=CARD_NETWORK,
        at=at + 0.011,
        ms=6,
        error=failed,
        code="500" if failed else "200",
    )
