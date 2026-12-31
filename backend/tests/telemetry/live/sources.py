"""A source that answers from a function instead of the network, and remembers what it was asked."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qsl

import httpx

from sre_agent.domain.inventory import Inventory
from sre_agent.telemetry.live.source import Source, SourceSettings

START = 1_700_000_040  # a whole minute

SHOP = Inventory.model_validate(
    {
        "services": [
            {"name": "frontend", "addresses": ["frontend:8080"]},
            {
                "name": "checkout",
                "aliases": ["checkoutservice", "oteldemo.CheckoutService"],
                "addresses": ["checkout:5050"],
            },
            {"name": "payment", "aliases": ["oteldemo.PaymentService"], "addresses": ["payment:50051"]},
            {"name": "cart", "aliases": ["oteldemo.CartService"], "addresses": ["cart:7070"]},
        ]
    }
)


class Fake:
    """Use ``source`` with an adapter, then look at ``asked``: one mapping of parameters per request."""

    def __init__(
        self, answer: Callable[[dict[str, str]], Any], *, name: str = "source", **settings: Any
    ) -> None:
        self.requests: list[httpx.Request] = []
        self.asked: list[dict[str, str]] = []
        self._answer = answer
        self.source = Source(
            name,
            SourceSettings.model_validate({"url": "http://source.test/base", **settings}),
            transport=httpx.MockTransport(self._handle),
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        form = request.headers.get("content-type") == "application/x-www-form-urlencoded"
        said = dict(parse_qsl(request.content.decode())) if form else dict(request.url.params)
        self.requests.append(request)
        self.asked.append(said)
        answer = self._answer(said)
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)


def always(answer: Any) -> Callable[[dict[str, str]], Any]:
    return lambda _: answer


def at(when: float) -> Callable[[], float]:
    return lambda: when
