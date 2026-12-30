"""The demo shop as its four sources show it: forty minutes, with one of its two payment faults.

Names, messages and quirks are copied from the demo's sources at 3.2.0 (docs/DECISIONS.md §10.4). What turns
a fault on is reported here too, as in the real shop, so that a test can tell it never leaves our tools.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qsl

import httpx

from sre_agent.domain.alert import Alert
from sre_agent.domain.inventory import Inventory
from tests.telemetry.live.lines import found, line, moment
from tests.telemetry.live.objects import DAY, replica_set, scaled
from tests.telemetry.live.otlp import CLIENT, ERROR, INTERNAL, SERVER, answer, span
from tests.telemetry.live.sources import START

Fault = Literal["paymentFailure", "paymentUnreachable"]
type Spans = list[tuple[str, dict[str, Any]]]  # who recorded it, and the span

DEPLOY = Path(__file__).resolve().parents[4] / "deploy/otel-demo"
INVENTORY = Inventory.model_validate_json((DEPLOY / "inventory.json").read_text())
ALERT = Alert(
    fingerprint="f",
    service="frontend",
    affected_route="POST /api/checkout",
    severity="high",
    onset=START + 30 * 60,
)

MINUTES = 40
BROKE_AT = 28 * 60  # two minutes before the alert
ORDERS, VISITS = 12, 24  # a minute
INVALID = "Payment request failed. Invalid token. demo.user_context.loyalty_level=gold"
NOWHERE = "name resolver error: produced zero addresses"


class Demo:
    """``transport`` answers for all four sources. ``said`` is everything each of them answered."""

    def __init__(self, fault: Fault | None, *, cluster: bool) -> None:
        self.fault = fault
        self.cluster = cluster
        self.said: dict[str, str] = defaultdict(str)
        self.paths: list[str] = []
        self.down: set[str] = set()
        self.transport = httpx.MockTransport(self._answer)
        self.traces = [
            trace
            for minute in range(MINUTES)
            for trace in [
                *(self._order(minute * ORDERS + n, minute * 60 + n * 60 / ORDERS) for n in range(ORDERS)),
                *(_visit(minute * VISITS + n, minute * 60 + n * 60 / VISITS) for n in range(VISITS)),
            ]
        ]
        self.lines = [(moment(one["observedTimestamp"]), one) for one in self._lines()]

    @property
    def config(self) -> dict[str, Any]:
        """The settings that are shipped for each way to run the shop."""
        config: dict[str, Any] = json.loads(
            (DEPLOY / f"{'kubernetes' if self.cluster else 'compose'}.json").read_text()
        )
        if self.cluster:  # the credentials of a pod, which we are not in
            del config["kubernetes"]["api"]["token_file"], config["kubernetes"]["api"]["ca_file"]
        return config

    def broken(self, at: float) -> bool:
        return self.fault is not None and at >= BROKE_AT

    def _answer(self, request: httpx.Request) -> httpx.Response:
        source = request.url.host.partition(".")[0]
        self.paths.append(request.url.path)
        if source in self.down:
            return httpx.Response(503, text="no server is available")
        answers = {
            "prometheus": self._prometheus,
            "jaeger": self._jaeger,
            "opensearch": self._opensearch,
            "kubernetes": self._kubernetes,
        }
        said = answers[source](request)
        response = said if isinstance(said, httpx.Response) else httpx.Response(200, json=said)
        self.said[source] += response.text
        return response

    # --- traces ---------------------------------------------------------------

    def _jaeger(self, request: httpx.Request) -> Any:
        assert request.url.path == "/jaeger/ui/api/v3/traces"
        asked = request.url.params
        first, last = (moment(asked[f"query.startTime{end}"]).timestamp() - START for end in ("Min", "Max"))
        traces = [t for t in self.traces if first <= _began(t[0][1]) < last]
        if not traces:
            return httpx.Response(404, text="rpc error: No traces found")
        by_service: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for service, one in (pair for trace in traces[: int(asked["query.searchDepth"])] for pair in trace):
            by_service[service].append(one)
        return answer(*by_service.items(), version="3.2.0")

    def _order(self, n: int, at: float) -> Spans:
        """What a click on "Place order" leaves behind."""
        t, broken = f"order{n}", self.broken(at)
        refused = broken and self.fault == "paymentFailure"
        lost = broken and self.fault == "paymentUnreachable"
        why = {"message": INVALID if refused else NOWHERE, "status": ERROR} if broken else {}
        up = {"status": ERROR} if broken else {}
        told = {**up, "message": f"failed to charge card: could not charge the card: {_rpc(broken, refused)}"}
        http = {"http.response.status_code": 500 if broken else 200}
        envoy = {"http.status_code": "500", "error": "true"} if broken else {"http.status_code": "200"}
        spans = [
            ("load-generator", span(t, "user", CLIENT, name="POST", at=at, ms=60, **up)),
            (
                "frontend-proxy",
                span(
                    t,
                    "ingress",
                    SERVER,
                    parent="user",
                    name="ingress",
                    at=at + 0.001,
                    ms=58,
                    has={"http.url": "http://frontend-proxy:8080/api/checkout", **envoy},
                ),
            ),
            (
                "frontend-proxy",
                span(
                    t,
                    "egress",
                    CLIENT,
                    parent="ingress",
                    name="router frontend egress",
                    at=at + 0.002,
                    ms=56,
                    has={"upstream_cluster": "frontend", "upstream_cluster.name": "frontend", **envoy},
                ),
            ),
            (
                "frontend",
                span(
                    t,
                    "page",
                    SERVER,
                    parent="egress",
                    name="POST /api/checkout",
                    at=at + 0.003,
                    ms=54,
                    has={"http.request.method": "POST", "http.route": "/api/checkout", **http},
                    **up,
                ),
            ),
            (
                "frontend",
                span(
                    t,
                    "place",
                    CLIENT,
                    parent="page",
                    name="grpc.oteldemo.CheckoutService/PlaceOrder",
                    at=at + 0.005,
                    ms=48,
                    has=_grpc("CheckoutService", "PlaceOrder", 13 if broken else 0)
                    | {"net.peer.name": "checkout", "net.peer.port": 5050},
                    **told if broken else {},
                ),
            ),
            (
                "checkout",
                span(
                    t,
                    "placed",
                    SERVER,
                    parent="place",
                    name="oteldemo.CheckoutService/PlaceOrder",
                    at=at + 0.006,
                    ms=46,
                    has=_grpc("CheckoutService", "PlaceOrder", 13 if broken else 0),
                    events=[_flag("paymentUnreachable", "on" if lost else "off")],
                    **told if broken else {},
                ),
            ),
            *_switch_read(t, "checkout", "placed", "ResolveBoolean", at + 0.007),
            *_cart(t, "checkout", "placed", at + 0.01),
            (
                "checkout",
                span(
                    t,
                    "pay",
                    CLIENT,
                    parent="placed",
                    name="oteldemo.PaymentService/Charge",
                    at=at + 0.02,
                    ms=2 if lost else 14,
                    has=_grpc("PaymentService", "Charge", 14 if lost else 2 if refused else 0)
                    # The address of the connection, so there is none without one.
                    | ({} if lost else {"server.address": "172.18.0.14", "server.port": 50051}),
                    **why,
                ),
            ),
        ]
        if lost:
            return spans
        return [
            *spans,
            (
                "payment",
                span(
                    t,
                    "paid",
                    SERVER,
                    parent="pay",
                    name="grpc.oteldemo.PaymentService/Charge",
                    at=at + 0.021,
                    ms=12,
                    has=_grpc("PaymentService", "Charge", 2 if refused else 0),
                    **why,
                ),
            ),
            (
                "payment",
                span(t, "charge", INTERNAL, parent="paid", name="charge", at=at + 0.022, ms=10, **why),
            ),
            *_switch_read(t, "payment", "charge", "ResolveFloat", at + 0.023),
        ]

    # --- metrics --------------------------------------------------------------

    def _prometheus(self, request: httpx.Request) -> Any:
        """Counted from the same traces, like the span metrics connector does."""
        assert (request.method, request.url.path) == ("POST", "/api/v1/query_range")
        asked = dict(parse_qsl(request.content.decode()))
        first, last = int(asked["start"]), int(asked["end"])
        return {
            "status": "success",
            "data": {
                "resultType": "matrix",
                "result": [
                    {"metric": labels, "values": [[t, str(v)] for t, v in values if first <= t <= last]}
                    for labels, values in self._series(asked["query"])
                ],
            },
        }

    def _series(self, query: str) -> Iterator[tuple[dict[str, str], list[tuple[int, float]]]]:
        served = [
            (service, int(_began(s) // 60), s) for t in self.traces for service, s in t if s["kind"] == SERVER
        ]
        if "traces_span_metrics_calls_total" in query:
            calls = Counter(
                (service, "ERROR" if s["status"].get("code") == ERROR else "UNSET", minute)
                for service, minute, s in served
            )
            for service, status in sorted({key[:2] for key in calls}):
                yield (
                    {"service_name": service, "status_code": f"STATUS_CODE_{status}"},
                    [(_end(m), calls[service, status, m]) for m in range(MINUTES)],
                )
        elif "traces_span_metrics_duration_milliseconds_bucket" in query:
            took: dict[tuple[str, int], list[float]] = defaultdict(list)
            for service, minute, s in served:
                took[service, minute].append((int(s["endTimeUnixNano"]) - int(s["startTimeUnixNano"])) / 1e6)
            for service in sorted({service for service, _ in took}):
                yield (
                    {"service_name": service},
                    [(_end(m), max(took.get((service, m), [float("nan")]))) for m in range(MINUTES)],
                )
        else:
            yield from self._resources(query)

    def _resources(self, query: str) -> Iterator[tuple[dict[str, str], list[tuple[int, float]]]]:
        """Each way to run the shop has its own names for the same things, and no others."""
        names = {
            "k8s_pod_cpu_time_seconds_total": ("service_name", "cpu"),
            "k8s_pod_memory_working_set_bytes": ("service_name", "memory"),
            "container_fs_reads_bytes_total": ("container", "disk"),
            "container_fs_writes_bytes_total": ("container", "disk"),
            "container_sockets": ("container", "sockets"),
        }
        if not self.cluster:
            names = {
                "container_cpu_usage_nanoseconds_total": ("container_name", "cpu"),
                "container_memory_usage_total_bytes": ("container_name", "memory"),
                "container_blockio_io_service_bytes_recursive_total": ("container_name", "disk"),
            }
        for metric, (label, what) in names.items():
            if metric in query:
                for service in [*INVENTORY.names, "flagd", "flagd-ui", "load-generator"]:
                    values = [(_end(m), self._level(what, service, m)) for m in range(MINUTES)]
                    yield {label: service}, values

    def _level(self, what: str, service: str, minute: int) -> float:
        level = {"cpu": 4.0, "memory": 8e7, "disk": 2e3, "sockets": 14.0}[what] * (1 + minute % 3 / 50)
        # Checkout opens a new client for every lost charge, and each of them keeps looking up the address.
        busy = self.fault == "paymentUnreachable" and self.broken(minute * 60) and service == "checkout"
        return level * 4 if busy and what in ("cpu", "sockets") else level

    # --- logs -----------------------------------------------------------------

    def _opensearch(self, request: httpx.Request) -> Any:
        assert (request.method, request.url.path) == ("POST", "/otel-logs-*/_search")
        asked = json.loads(request.content)
        by_service, arrived = None, None
        for one in asked["query"]["bool"]["filter"]:
            by_service = one.get("terms", {}).get("resource.service.name.keyword", by_service)
            arrived = one.get("range", {}).get("observedTimestamp", arrived)
        assert arrived is not None
        after, before = moment(arrived.get("gte", "1970-01-01T00:00:00Z")), moment(arrived["lt"])
        severe = "severity.number" in json.dumps(asked["sort"])
        hits = [
            (one["severity"].get("number", 0) if severe else 0, when, n)
            for n, (when, one) in enumerate(self.lines)
            if after <= when < before
            and (by_service is None or one["resource"]["service.name"] in by_service)
        ]
        best = sorted(hits, reverse=True)[: asked["size"]]
        return found(*(self.lines[n][1] for *_, n in best), total=len(hits))

    def _lines(self) -> Iterator[dict[str, Any]]:
        if self.fault:
            yield line("flagd", "configuration change (filesystem): demo.flagd.json", at=BROKE_AT, number=9)
        for n in range(MINUTES * ORDERS):
            at = n * 60 / ORDERS
            broken = self.broken(at)
            refused = broken and self.fault == "paymentFailure"
            flag = {"feature_flag.key": self.fault or "paymentFailure"}
            yield line("flagd", "evaluated feature flag", at=at, number=5, has=flag)
            yield line("frontend-proxy", f'"POST /api/checkout HTTP/1.1" {500 if broken else 200}', at=at)
            yield line("frontend-proxy", '"POST /flagservice/flagd.evaluation.v1/EventStream" 200', at=at)
            yield line("checkout", "placing order", at=at, number=9, text="INFO")
            paid = [] if broken and not refused else [("Charge request received.", 9)]
            if refused:
                paid.append((INVALID, 13))
            elif not broken:
                paid.append(("Transaction complete.", 9))
                yield line("checkout", f"Order placed: {n:08x}, 1 distinct items", at=at, number=9)
            for body, number in paid:  # both of its log exporters send every line
                yield from [line("payment", body, at=at, number=number)] * 2
            if broken:
                error = f"could not charge the card: {_rpc(broken, refused)}"
                told = {"error": error, "server.address": "payment:50051", "demo.order.id": f"{n:08x}"}
                yield line("checkout", f"failed to charge card: {error}", at=at, number=17, has=told)

    # --- changes --------------------------------------------------------------

    def _kubernetes(self, request: httpx.Request) -> Any:
        kinds = {
            "/apis/apps/v1/namespaces/otel-demo/replicasets": self._replica_sets,
            "/api/v1/namespaces/otel-demo/events": lambda: [
                scaled("ad", "Scaled up replica set ad-1 from 1 to 2", at=900)
            ],
        }
        return {"metadata": {"resourceVersion": "7"}, "items": kinds[request.url.path]()}

    def _replica_sets(self) -> list[dict[str, Any]]:
        before = [replica_set(s, 1, at=-30 * DAY) for s in (*INVENTORY.names, "flagd")]
        rollout = replica_set("cart", 2, image="ghcr.io/shop/demo:1.1", at=8 * 60)  # and it is innocent
        switched = replica_set("flagd", 2, env={"FLAGS": str(self.fault)}, at=BROKE_AT)
        return [*before, rollout, *([switched] if self.fault else [])]


def _visit(n: int, at: float) -> Spans:
    """Looking into the cart, which goes well throughout."""
    t = f"visit{n}"
    has = {"http.request.method": "GET", "http.route": "/api/cart", "http.response.status_code": 200}
    page = span(t, "page", SERVER, name="GET /api/cart", at=at, ms=12, has=has)
    return [("frontend", page), *_cart(t, "frontend", "page", at + 0.002)]


def _cart(trace: str, caller: str, parent: str, at: float) -> Spans:
    has = _grpc("CartService", "GetCart", 0)
    name = "oteldemo.CartService/GetCart"
    return [
        (caller, span(trace, "to-cart", CLIENT, parent=parent, name=name, at=at, ms=6, has=has)),
        ("cart", span(trace, "cart", SERVER, parent="to-cart", name=name, at=at + 0.001, ms=4, has=has)),
    ]


def _switch_read(trace: str, caller: str, parent: str, method: str, at: float) -> Spans:
    name = f"flagd.evaluation.v1.Service/{method}"
    asks = span(trace, f"{caller}-asks", CLIENT, parent=parent, name=name, at=at, ms=1)
    has = {"feature_flag.key": "paymentFailure", "feature_flag.result.variant": "on"}
    return [
        (caller, asks),
        ("flagd", span(trace, f"{caller}-told", SERVER, parent=asks["spanId"], name=name, at=at, has=has)),
    ]


def _flag(key: str, variant: str) -> dict[str, Any]:
    return {"feature_flag.key": key, "feature_flag.result.variant": variant}


def _grpc(service: str, method: str, code: int) -> dict[str, Any]:
    return {
        "rpc.system": "grpc",
        "rpc.service": f"oteldemo.{service}",
        "rpc.method": method,
        "rpc.grpc.status_code": code,
    }


def _rpc(broken: bool, refused: bool) -> str:
    code, said = ("Unknown", INVALID) if refused else ("Unavailable", NOWHERE)
    return f"rpc error: code = {code} desc = {said}" if broken else ""


def _began(one: dict[str, Any]) -> float:
    return int(one["startTimeUnixNano"]) / 1e9 - START


def _end(minute: int) -> int:
    return START + (minute + 1) * 60
