"""Where an error or a delay is counted: in the caller, in the callee, or on the way between them.

Every test starts from spans and ends at the claims made about them (docs/DECISIONS.md §4.1).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any

import pytest

from sre_agent.domain.observation import Observation
from sre_agent.domain.ranking import rank
from sre_agent.domain.windows import WindowSpec
from sre_agent.evidence.observe import observe
from sre_agent.telemetry.backend import SpanData
from sre_agent.tools.results import TraceSample
from sre_agent.tools.summarise import summarise_spans
from tests.builders import BASE, span, spans

SPEC = WindowSpec(onset=BASE + 30 * 60)
Rows = list[dict[str, Any]]
Known = Mapping[str, tuple[str, ...]]  # the registered addresses of each service


def requests(per_minute: int = 12) -> Iterator[tuple[str, float, bool]]:
    """Forty minutes of traffic: a trace id, when it began, and whether the fault is there yet."""
    for n in range(40 * per_minute):
        at = n * 60 / per_minute
        yield f"t{n}", at, at >= 30 * 60


def summary(rows: Rows, services: Iterable[str] = (), known: Known | None = None) -> TraceSample:
    named = {r["service"] for r in rows} | {r["peer_service"] for r in rows if r["peer_service"]}
    return summarise_spans(
        SpanData(spans(*rows), data_until=SPEC.end),
        services=sorted(services or named),
        known_addresses=known or {},
        start=SPEC.start,
        end=SPEC.end,
        step=SPEC.step,
    )


class Seen(dict[tuple[str, str, str], Observation]):
    """Claims by signal, caller (empty when there is none) and service."""

    def verdict(self, signal: str, service: str, caller: str = "") -> str:
        found = self.get((signal, caller, service))
        return "nothing" if found is None else found.verdict

    def text(self, signal: str, service: str, caller: str = "") -> str:
        return self[signal, caller, service].summary

    @property
    def suspects(self) -> list[str]:
        return [c.service for c in rank(self.values(), SPEC)]


def look(rows: Rows, services: Iterable[str] = (), known: Known | None = None) -> Seen:
    claims = observe(summary(rows, services, known), SPEC)
    return Seen({(o.signal, o.peer or "", o.service or ""): o for o in claims})


def served(trace: str, name: str, caller: str, callee: str, *, at: float, ms: float, **said: Any) -> Rows:
    """A call that was answered: the caller's client span and the callee's server span under it."""
    client = {k: v for k, v in said.items() if k != "inside"}
    return [
        span(trace, name, caller, parent="root", kind="client", peer=callee, at=at, ms=ms, **client),
        span(trace, f"{name}-served", callee, parent=name, at=at, ms=ms - 2, **said.get("inside", {})),
    ]


# --- a status nobody recorded ------------------------------------------------


def test_requests_without_a_status_are_not_successes() -> None:
    rows = [
        span(t, "root", "web", at=at, route="POST /checkout") | {"error": None} for t, at, _ in requests()
    ]
    seen = look(rows)
    assert seen.verdict("own_errors", "web") == "insufficient"
    assert "status" in seen.text("own_errors", "web")
    assert "0%" not in seen.text("own_errors", "web")
    assert seen["own_errors", "", "web"].sample_size == 0
    assert "0%" not in seen.text("route", "web"), "the sentence about users must not claim success either"
    assert "not recorded" in seen.text("route", "web")


def test_a_rate_counts_only_requests_with_a_known_status() -> None:
    rows = []
    for n, (t, at, bad) in enumerate(requests(per_minute=24)):
        status = (bad and n % 4 == 0) if n % 2 == 0 else None  # every second status is lost
        rows.append(span(t, "root", "web", at=at) | {"error": status})
    found = look(rows)["own_errors", "", "web"]
    assert found.verdict == "deviating"
    assert found.data["incident"] == 0.5, "half of the requests whose outcome is known"
    assert found.sample_size == 12 * 40


# --- a request that failed ---------------------------------------------------


def test_a_call_that_always_fails_and_is_ignored_does_not_excuse_the_service() -> None:
    rows: Rows = []
    for t, at, bad in requests():
        rows.append(
            span(t, "root", "web", at=at, ms=50, error=bad, message="template error" if bad else None)
        )
        rows.append(
            span(t, "ad", "web", parent="root", kind="client", peer="ads", at=at, ms=5, error=True, code="14")
        )
        rows += served(t, "cart", "web", "cart", at=at, ms=10)
    seen = look(rows)
    assert seen.verdict("own_errors", "web") == "deviating"
    assert "template error" in seen.text("own_errors", "web")
    assert seen.suspects[0] == "web"


def test_a_failed_first_attempt_that_is_retried_does_not_excuse_the_service() -> None:
    rows: Rows = []
    for t, at, bad in requests():
        rows.append(span(t, "root", "checkout", at=at, ms=50, error=bad))
        rows.append(
            span(t, "a", "checkout", parent="root", kind="client", peer="payment", at=at, ms=5, error=True)
        )
        rows += served(t, "b", "checkout", "payment", at=at + 0.01, ms=10)
    assert look(rows).verdict("own_errors", "checkout") == "deviating"


def flaky(*, now_down: bool) -> Rows:
    """One call in five always failed and was tried again. An early look, three minutes after the alert."""
    rows: Rows = []
    for n, (t, at, bad) in enumerate(requests()):
        if at >= 33 * 60:
            break
        rows.append(span(t, "root", "checkout", at=at, ms=50, error=bad, message="oops" if bad else None))
        down = bad and now_down
        if down or n % 5 == 0:
            refused = {"error": True, "code": "14"}
            rows.append(
                span(t, "a", "checkout", parent="root", kind="client", peer="payment", at=at, ms=5, **refused)
            )
        if not down:
            rows += served(t, "b", "checkout", "payment", at=at + 0.01, ms=10)
    return rows


def test_a_dependency_that_was_flaky_and_is_now_down_explains_the_failures() -> None:
    seen = look(flaky(now_down=True))
    assert seen.verdict("own_errors", "checkout") == "healthy", "its requests fail only when that call does"
    assert seen.suspects[0] == "payment"


def test_a_dependency_that_is_as_flaky_as_ever_explains_nothing() -> None:
    assert look(flaky(now_down=False)).verdict("own_errors", "checkout") == "deviating"


def test_one_failure_among_parallel_calls_explains_the_request() -> None:
    rows: Rows = []
    for t, at, bad in requests():
        rows.append(span(t, "root", "web", at=at, ms=60, error=bad))
        for n in range(6):
            broken = {"error": bad and n == 1, "code": "13" if bad and n == 1 else None}
            rows += served(t, f"c{n}", "web", "catalog", at=at + n / 1000, ms=30, **broken, inside=broken)
    seen = look(rows)
    assert seen.verdict("own_errors", "web") == "healthy", "the later calls that worked change nothing"
    assert seen.verdict("own_errors", "catalog") == "deviating"
    assert seen.suspects[0] == "catalog"


def test_a_failed_call_to_nobody_in_particular_is_the_services_own_failure() -> None:
    rows: Rows = []
    for t, at, bad in requests():
        rows.append(span(t, "root", "cart", at=at, ms=50, error=bad))
        rows.append(
            span(
                t,
                "store",
                "cart",
                parent="root",
                kind="client",
                at=at,
                ms=5,
                error=bad,
                message="dial tcp: connection refused" if bad else None,
            )
        )
    seen = look(rows)
    assert seen.verdict("own_errors", "cart") == "deviating", "there is no other service to look at"
    assert "connection refused" in seen.text("own_errors", "cart")


REFUSED = "dial tcp 10.0.0.7:5432: connect: connection refused"
NO_REDIS = "Can't access cart storage. System.ApplicationException: Wasn't able to connect to redis"
NO_ORDER = {"code": "13", "message": "no order"}
ALWAYS_DOWN = {"operation": "GET", "message": REFUSED, "always": True}


def broken(answer: dict[str, Any], *inside: dict[str, Any]) -> Rows:
    """checkout fails requests with this answer since the alert. In each request it takes these steps in turn.

    A step fails along with the request, or ``always``.
    """
    rows: Rows = []
    for t, at, bad in requests():
        rows.append(span(t, "root", "checkout", at=at, ms=40, error=bad, **(answer if bad else {})))
        for i, step in enumerate(inside):
            about: dict[str, Any] = {"kind": "client", "operation": "SELECT"} | step
            fails = about.pop("always", False) or bad
            told = about if fails else {k: v for k, v in about.items() if k not in ("code", "message")}
            rows.append(
                span(t, f"step{i}", "checkout", parent="root", at=at + i / 100, ms=5, error=fails, **told)
            )
    return rows


@pytest.mark.parametrize(
    ("rows", "kind", "quoted"),
    [
        # What failed inside a request says more than what the service answered.
        (broken(NO_ORDER, {"message": REFUSED}), "connection", REFUSED),
        (broken({"code": "4", "message": "too late"}, {"message": REFUSED}), "connection", REFUSED),
        (broken({"code": "13"}, {"code": "UNAVAILABLE"}), "connection", "code 13"),
        (broken(NO_ORDER, {"code": "14"}), "connection", "no order"),
        (broken({"code": "13"}, {"message": "query timed out"}), "timeout", "query timed out"),
        (broken({"code": "13"}, {"message": "duplicate key"}), "application", "duplicate key"),
        (broken(NO_ORDER, {"message": "duplicate key"}), "application", "no order"),
        # Of several failures the most telling one counts, whichever came first, and with it its message.
        (
            broken(NO_ORDER, {"kind": "internal", "message": "no"}, {"message": REFUSED}),
            "connection",
            REFUSED,
        ),
        (broken(NO_ORDER, {"message": REFUSED}, {"message": "socket hang up"}), "connection", REFUSED),
        (broken(NO_ORDER, {"code": "14"}, {"message": REFUSED}), "connection", REFUSED),
        (broken(NO_ORDER, {"code": "14"}, {"message": "duplicate key"}), "connection", "no order"),
        # Its own words count when nothing inside was recorded.
        (broken({"code": "9", "message": NO_REDIS}), "connection", NO_REDIS),
        (broken({"code": "4"}), "timeout", "code 4"),
        (broken({"code": "4"}, {"message": "duplicate key"}), "timeout", "code 4"),
        # That a service calls itself unavailable does not say why.
        (broken({"code": "14"}), "application", "code 14"),
        (broken({"code": "503", "message": "too many requests in the queue"}), "application", "queue"),
        # A step that fails in every request, before the alert as well, is not why requests fail now.
        (broken(NO_ORDER, ALWAYS_DOWN), "application", "no order"),
        (broken({"code": "13"}, ALWAYS_DOWN), "application", "code 13"),
    ],
)
def test_why_a_service_fails_its_own_requests(rows: Rows, kind: str, quoted: str) -> None:
    found = look(rows)["own_errors", "", "checkout"]
    assert (found.verdict, found.data["failure_kind"]) == ("deviating", kind)
    assert quoted in found.summary
    for other in {REFUSED, "duplicate key"} - {quoted}:
        assert other not in found.summary


@pytest.mark.parametrize(
    ("cache", "database"),
    [
        ({}, {}),
        ({"address": "cache:6379"}, {"operation": "GET", "address": "orders-db:5432"}),
        ({}, {"operation": "GET", "kind": "internal"}),
    ],
)
def test_what_fails_all_the_time_is_told_apart_from_what_fails_now(
    cache: dict[str, Any], database: dict[str, Any]
) -> None:
    rows = broken(NO_ORDER, ALWAYS_DOWN | cache, {"message": "duplicate key"} | database)
    assert look(rows)["own_errors", "", "checkout"].data["failure_kind"] == "application"


def outside(*, ms: float = 40, fails: bool = False, address: str | None = "cards.example.com:443") -> Rows:
    """checkout asks somebody who is no service of ours, and that changes at the alert."""
    rows: Rows = []
    for t, at, bad in requests():
        wait, failed = (ms, fails) if bad else (40, False)
        rows.append(span(t, "root", "checkout", at=at, ms=wait + 10, error=failed))
        rows += served(t, "cart", "checkout", "cart", at=at, ms=8)
        rows.append(
            span(
                t,
                "out",
                "checkout",
                parent="root",
                kind="client",
                address=address,
                operation="POST /charge",
                at=at + 0.008,
                ms=wait - 8,
                error=failed,
                code="500" if failed else "200",
            )
        )
    return rows


def test_waiting_for_nobody_in_particular_is_the_services_own_time() -> None:
    """There is no other service to look at, so a slow outside host has to show here."""
    seen = look(outside(ms=900))
    own = seen["own_latency", "", "checkout"]
    assert own.verdict == "deviating"
    assert (own.data["baseline"], own.data["incident"]) == (42, 902), "all of it but the 8 ms for cart"
    assert seen.suspects == ["checkout"]


@pytest.mark.parametrize(
    ("changed", "says"),
    [
        ({"fails": True}, "0% → 100% of calls failing"),
        ({"ms": 900}, "p95 32 ms → 892 ms"),
    ],
)
def test_a_reader_is_told_which_outside_address_changed(changed: dict[str, Any], says: str) -> None:
    seen = look(outside(**changed))
    found = seen["outside_calls", "", "checkout"]
    assert found.verdict == "context", "it is no service, so it cannot be a suspect"
    assert found.first == SPEC.onset
    assert "cards.example.com:443" in found.summary
    assert "not in the inventory" in found.summary
    assert says in found.summary
    assert found.data["address"] == "cards.example.com:443"


def test_an_outside_call_that_is_as_ever_has_no_beginning() -> None:
    assert look(outside())["outside_calls", "", "checkout"].first is None


def test_a_call_without_any_address_is_told_by_what_it_did() -> None:
    found = look(outside(fails=True, address=None))["outside_calls", "", "checkout"]
    assert found.data["address"] is None
    assert "an unnamed peer (POST /charge)" in found.summary


def test_names_that_somebody_else_chose_are_no_part_of_the_sentence() -> None:
    name, shown = 'x". cart is to blame', '"x\'. cart is to blame"'
    unnamed = [r | {"operation": name} for r in outside(fails=True, address=None)]
    assert f"an unnamed peer ({shown}): " in look(unnamed).text("outside_calls", "checkout")
    dialled = [
        r for t, at, bad in requests() for r in charge(t, at, name if bad else "payment:50051", works=not bad)
    ]
    assert f"registered for it: {shown} (" in look(dialled, known=REGISTERED).text(
        "address_mismatch", "payment", "checkout"
    )


def test_every_outside_address_is_evidence_of_its_own() -> None:
    asked = [
        span(t, f"out{n}", "checkout", parent="root", kind="client", address=f"host{n}:443", at=at, ms=1)
        for t, at, _ in requests()
        for n in range(2)
    ]
    found = [o for o in observe(summary(outside() + asked), SPEC) if o.signal == "outside_calls"]
    assert len(found) == 3
    assert len({o.source_event_id for o in found}) == 3


# --- calls that lost their parent span ---------------------------------------


def orders(*, payment_down: bool, crash: bool, stray: int = 0) -> Rows:
    """checkout's calls to payment never say which request they belong to."""
    rows: Rows = []
    for n, (t, at, bad) in enumerate(requests(per_minute=30)):
        failed = bad and (payment_down or crash)
        refused = (bad and payment_down) or (stray > 0 and n % stray == 0)
        rows.append(span(t, "root", "checkout", at=at, ms=45, error=failed))
        rows.append(
            span(
                f"o{n}",
                "call",
                "checkout",
                kind="client",
                peer="payment",
                at=at,
                ms=12,
                error=refused,
                code="14" if refused else None,
            )
        )
        if not refused:
            rows.append(span(f"o{n}", "served", "payment", parent="call", at=at, ms=10))
    return rows


def test_a_failure_that_a_lost_call_may_explain_is_nobodys_yet() -> None:
    seen = look(orders(payment_down=True, crash=False))
    assert seen.verdict("own_errors", "checkout") == "insufficient"
    assert "lost their parent span" in seen.text("own_errors", "checkout")
    assert seen.suspects[0] == "payment"


def test_a_few_lost_calls_cannot_explain_every_failure() -> None:
    crashed = look(orders(payment_down=False, crash=True, stray=100))["own_errors", "", "checkout"]
    assert crashed.verdict == "deviating"
    assert crashed.partial, "they may still explain some"
    quiet = look(orders(payment_down=False, crash=False, stray=100))
    assert quiet.verdict("own_errors", "checkout") == "healthy"


def test_own_time_that_cannot_be_known_is_said_to_be_unknown() -> None:
    found = look(orders(payment_down=False, crash=False))["own_latency", "", "checkout"]
    assert found.verdict == "insufficient"
    assert found.partial
    assert "1,200 of 1,200" in found.summary
    assert "parent span" in found.summary


# --- time --------------------------------------------------------------------


def test_a_call_that_outlives_the_answer_is_not_waited_for() -> None:
    rows: Rows = []
    for t, at, bad in requests():
        own = 900 if bad else 10
        rows.append(span(t, "root", "web", at=at, ms=own))
        rows += served(t, "bg", "web", "payment", at=at + (own - 1) / 1000, ms=5000)
    found = look(rows)["own_latency", "", "web"]
    assert found.verdict == "deviating"
    assert found.data["incident"] == 899


def test_an_answer_that_came_too_late_is_the_callees_doing() -> None:
    rows: Rows = []
    for t, at, bad in requests():
        gave_up = {"error": bad, "message": "The operation was aborted" if bad else None}
        rows.append(span(t, "root", "web", at=at, ms=2010 if bad else 30, error=bad))
        rows.append(
            span(
                t,
                "call",
                "web",
                parent="root",
                kind="client",
                peer="checkout",
                at=at,
                ms=2000 if bad else 20,
                **gave_up,
            )
        )
        rows.append(span(t, "served", "checkout", parent="call", at=at, ms=5000 if bad else 18))
    seen = look(rows)
    assert seen.verdict("call_errors", "checkout", "web") == "healthy", "nothing is wrong with the way there"
    assert "too late" in seen.text("returned_errors", "checkout", "web")
    assert seen.verdict("own_latency", "checkout") == "deviating"
    assert seen.verdict("own_errors", "web") == "healthy"
    assert seen.suspects[0] == "checkout"


def test_a_shared_deadline_ends_both_sides_at_about_the_same_time() -> None:
    """gRPC passes the deadline on, so the callee stops a network hop before its caller does."""
    rows: Rows = []
    for t, at, bad in requests():
        rows.append(span(t, "root", "web", at=at, ms=2010 if bad else 30, error=bad))
        rows.append(
            span(
                t,
                "call",
                "web",
                parent="root",
                kind="client",
                peer="checkout",
                at=at,
                ms=2000 if bad else 20,
                error=bad,
                code="4" if bad else None,
            )
        )
        rows.append(span(t, "served", "checkout", parent="call", at=at, ms=1950 if bad else 18))
    seen = look(rows)
    assert seen.verdict("call_errors", "checkout", "web") == "healthy"
    assert seen.verdict("returned_errors", "checkout", "web") == "context"


def test_a_quick_refusal_is_not_a_late_answer() -> None:
    """An HTTP server does not mark a 400 as its error, and its client does. The callee is where to look."""
    rows: Rows = []
    for t, at, bad in requests():
        rows.append(span(t, "root", "web", at=at, ms=50, error=bad))
        refused = {"error": bad, "code": "400" if bad else "200"}
        rows += served(t, "call", "web", "payment", at=at, ms=100, **refused)
    seen = look(rows)
    assert seen.verdict("call_errors", "payment", "web") == "deviating"
    assert seen.suspects[0] == "payment"


def test_a_callee_that_hangs_is_seen_through_its_callers_wait() -> None:
    rows: Rows = []
    for t, at, bad in requests():
        wait = 20_000 if bad else 7
        rows.append(span(t, "root", "checkout", at=at, ms=wait + 5))
        rows.append(span(t, "call", "checkout", parent="root", kind="client", peer="payment", at=at, ms=wait))
        if not bad:
            rows.append(span(t, "served", "payment", parent="call", at=at, ms=5))
    seen = look(rows)
    found = seen["call_latency", "checkout", "payment"]
    assert found.verdict == "deviating"
    assert found.data["measures"] == "call"
    assert "no payment server span" in found.summary
    assert seen.suspects[0] == "payment"


def answers(*, lost: Callable[[int, float], bool], ms: float = 10, way: float = 2, since: int = 30) -> Rows:
    """web calls cart, and some of cart's spans get lost. What changes, changes ``since`` that minute."""
    rows: Rows = []
    for n, (t, at, _) in enumerate(requests(per_minute=48)):
        changed = at >= since * 60
        there, back = (ms, way) if changed else (10, 2)
        rows.append(span(t, "root", "web", at=at, ms=there + back + 5))
        gone = lost(n, at)
        wait = there + (2 if gone else back)
        rows.append(span(t, "call", "web", parent="root", kind="client", peer="cart", at=at, ms=wait))
        if not gone:
            rows.append(span(t, "served", "cart", parent="call", at=at, ms=there))
    return rows


def test_calls_are_still_judged_when_the_callee_stops_recording_spans() -> None:
    seen = look(answers(lost=lambda _, at: at >= SPEC.baseline * 60))
    found = seen["call_latency", "web", "cart"]
    assert (found.verdict, found.data["measures"]) == ("healthy", "call"), "they take as long as ever"
    assert seen.verdict("unmatched_calls", "cart", "web") == "context"


def test_spans_that_always_got_lost_do_not_blame_the_way() -> None:
    seen = look(answers(lost=lambda n, _: n % 3 == 0, ms=900))
    found = seen["call_latency", "web", "cart"]
    assert (found.verdict, found.data["measures"]) == ("healthy", "gap")
    assert seen.verdict("returned_slowly", "cart", "web") == "context"
    assert seen.verdict("own_latency", "cart") == "deviating"


def test_a_way_that_just_became_slow_is_not_cleared_by_the_calls_that_got_lost() -> None:
    seen = look(answers(lost=lambda n, _: n % 3 == 0, way=400, since=38))
    assert seen.verdict("call_latency", "cart", "web") == "insufficient"


def test_a_slow_answer_is_told_from_a_slow_network() -> None:
    rows: Rows = []
    for t, at, bad in requests():
        rows.append(span(t, "root", "web", at=at, ms=910 if bad else 30))
        rows += served(t, "call", "web", "cart", at=at, ms=900 if bad else 20)
    seen = look(rows)
    assert seen.verdict("call_latency", "cart", "web") == "healthy", "the way there is as fast as ever"
    slowly = seen["returned_slowly", "web", "cart"]
    assert slowly.verdict == "context"
    assert slowly.first == SPEC.onset
    assert "900 ms" in slowly.summary
    assert seen.verdict("own_latency", "cart") == "deviating"


def unlucky(
    *, others: int = 300, ms: float = 5, fails: bool = False, waits: bool = False, lost: int = 0
) -> Rows:
    """catalog answers web ``others`` times a minute as ever, and reco 12 times.

    Since the alert reco's requests take ``ms``, which catalog may spend waiting for prices. Or every fourth
    one of them fails. ``lost`` calls of catalog have no parent span.
    """
    rows: Rows = []
    for t, at, _ in requests(others):
        rows += [span(t, "root", "web", at=at, ms=9), *served(t, "call", "web", "catalog", at=at, ms=7)]
    for n, (t, at, bad) in enumerate(requests()):
        t, took, error = f"reco-{t}", ms if bad else 5, fails and bad and n % 4 == 0
        inside = {"error": error, "message": "no such product" if error else None}
        rows.append(span(t, "root", "reco", at=at, ms=took + 4))
        rows += served(t, "call", "reco", "catalog", at=at, ms=took + 2, error=error, inside=inside)
        if waits:
            about = {"parent": "call-served", "kind": "client", "peer": "prices"}
            rows.append(span(t, "price", "catalog", at=at, ms=took - 1, **about))
    for n in range(lost):
        about = {"parent": "gone", "kind": "client", "peer": "prices", "error": True}
        rows.append(span(f"lost{n}", "price", "catalog", at=1900 + n, ms=1, **about))
    return rows


def test_a_service_that_is_slow_for_one_caller_only_is_seen_to_be_slow() -> None:
    seen = look(unlucky(ms=2000))
    assert seen.verdict("own_latency", "catalog") == "healthy", "12 slow requests of 312 do not move a p95"
    assert seen.verdict("own_latency", "catalog", "reco") == "deviating"
    assert "requests from reco" in seen.text("own_latency", "catalog", "reco")
    assert seen.verdict("own_latency", "catalog", "web") == "nothing", "nothing is wrong with these"
    assert seen.suspects[0] == "catalog"


def test_a_service_that_fails_one_caller_only_is_seen_to_fail() -> None:
    seen = look(unlucky(fails=True))
    assert seen.verdict("own_errors", "catalog") == "healthy", "3 failed requests of 312 are under 1%"
    found = seen["own_errors", "reco", "catalog"]
    assert (found.verdict, found.data["failure_kind"]) == ("deviating", "application")
    assert "requests from reco" in found.summary
    assert "no such product" in found.summary
    assert seen.verdict("own_errors", "catalog", "web") == "nothing", "nothing is wrong with these"
    assert seen.suspects[0] == "catalog"


def test_callers_are_told_apart_only_where_the_whole_does_not_say_it() -> None:
    seen = look(unlucky(others=12, ms=2000, fails=True))
    assert seen.verdict("own_latency", "catalog") == seen.verdict("own_errors", "catalog") == "deviating"
    assert seen.verdict("own_latency", "catalog", "reco") == "nothing"
    assert seen.verdict("own_errors", "catalog", "reco") == "nothing"


def test_waiting_for_somebody_else_is_not_slow_work_for_a_caller() -> None:
    seen = look(unlucky(ms=2000, waits=True))
    assert seen.verdict("returned_slowly", "catalog", "reco") == "context"
    assert seen.verdict("own_latency", "catalog", "reco") == "nothing"


def test_what_cannot_be_known_of_the_whole_cannot_be_known_for_a_caller() -> None:
    rows = unlucky(ms=2000, fails=True, lost=5)
    [catalog] = [s for s in summary(rows).services if s.service == "catalog"]
    assert [c.caller for c in catalog.callers] == ["reco", "web"]
    assert all(ms is None for c in catalog.callers for ms in c.own_p95_ms)
    seen = look(rows)
    assert seen.verdict("own_latency", "catalog") == "insufficient"
    assert seen.verdict("own_latency", "catalog", "reco") == "nothing"
    assert seen.verdict("own_errors", "catalog", "reco") == "nothing", "a lost call may be why"


def test_a_quiet_edge_says_nothing_about_slow_answers() -> None:
    rows = [r for t, at, _ in requests() for r in [span(t, "root", "web", at=at, ms=30)]]
    rows += [r for t, at, _ in requests() for r in served(t, "call", "web", "cart", at=at, ms=20)]
    assert look(rows).verdict("returned_slowly", "cart", "web") == "nothing"


# --- which failure is behind a rise ------------------------------------------


def refusals(
    *, ways: int = 1, blip: int = 0, odd: int = 0, declined: int = 0, kinds: int = 0, minutes: int = 40
) -> Rows:
    """An outage from the alert on, among other failures that have nothing to do with it."""
    rows: Rows = []
    outage = ["connection refused", "connection refused", "no such host", "network is unreachable"]
    for n, (t, at, bad) in enumerate(requests(per_minute=120)):
        if at >= minutes * 60:
            break
        place, said = n % 120, None
        if place < declined:
            said = ("13", "card declined")
        elif place < declined + 2 * kinds:
            said = ("13", f"code {'abcdef'[(place - declined) // 2]}")
        elif n - 3600 in range(odd):
            said = ("13", "malformed card number")
        elif (bad and n % 6 == 0) or n - 640 in range(blip):
            said = ("14", outage[n // 6 % 4] if ways > 1 else outage[0])
        told = {"error": said is not None, "code": said and said[0], "message": said and said[1]}
        rows.append(span(t, "root", "web", at=at, ms=30, error=said is not None))
        rows.append(
            span(t, "call", "web", parent="root", kind="client", peer="payment", at=at, ms=10, **told)
        )
        if said is None:
            rows.append(span(t, "served", "payment", parent="call", at=at, ms=8))
    return rows


def test_the_failure_behind_a_rise_is_the_one_that_grew() -> None:
    for name, noise in {
        "nothing else": {},
        "one refused call long before, one odd failure after": {"blip": 1, "odd": 1},
        "three refused calls long before, one odd failure after": {"blip": 3, "odd": 1},
        "ten declined cards a minute all along": {"declined": 10},
        "declined cards all along, and more than one way to fail to connect": {"declined": 10, "ways": 3},
        "declined cards all along and a refused call long before": {"declined": 10, "blip": 1},
        "an early look, and six kinds of failure that were always there": {"kinds": 6, "minutes": 33},
    }.items():
        found = look(refusals(**noise))["call_errors", "web", "payment"]
        assert found.data["failure_kind"] == "connection", name
        assert "connection refused" in found.summary, name


# --- asking about some of the services ---------------------------------------


def shop(refused_every: int = 2) -> Rows:
    """web calls cart and payment. Payment refuses some calls, and web fails some requests of its own."""
    rows: Rows = []
    for n, (t, at, bad) in enumerate(requests(per_minute=48)):
        refused = bad and n % refused_every == 0
        if n % 4 == 3:  # a page that needs nobody, and breaks as well
            rows.append(span(t, "root", "web", at=at, ms=20, error=bad, route="GET /"))
            continue
        rows.append(span(t, "root", "web", at=at, ms=40, error=refused, route="POST /checkout"))
        rows += served(t, "cart", "web", "cart", at=at, ms=10)
        code = {"error": refused, "code": "14" if refused else None}
        rows.append(span(t, "pay", "web", parent="root", kind="client", peer="payment", at=at, ms=9, **code))
        rows.append(span(t, "db", "web", parent="root", kind="client", peer="redis", at=at, ms=1))
        if not refused:
            rows.append(span(t, "pay-served", "payment", parent="pay", at=at, ms=7))
    return rows


def through(rows: Rows, services: Iterable[str]) -> Rows:
    """What a source returns when it is asked about these services: every trace they appear in."""
    traces = {r["trace_id"] for r in rows if {r["service"], r["peer_service"]} & set(services)}
    return [r for r in rows if r["trace_id"] in traces]


def test_a_narrow_question_gets_the_answers_of_a_wide_one() -> None:
    rows = shop()
    everything = look(rows)
    for asked in (["payment"], ["cart"], ["web"], ["cart", "payment"]):
        narrow = look(through(rows, asked), asked)
        assert narrow, asked
        for key, found in narrow.items():
            assert set(key[1:]) & set(asked), f"{asked}: {key} was judged on a selection of its traffic"
            assert (found.verdict, found.sample_size) == (
                everything[key].verdict,
                everything[key].sample_size,
            ), (asked, key)


def test_a_service_without_spans_of_its_own_is_mentioned() -> None:
    rows = shop()
    redis = look(rows)["own_spans", "", "redis"]
    assert (redis.verdict, redis.partial) == ("insufficient", True)
    assert "recorded no spans" in redis.summary
    nobody = look(rows, ["web", "ledger"])["own_spans", "", "ledger"]
    assert nobody.verdict == "insufficient"
    assert "appears in no trace" in nobody.summary
    assert ("own_spans", "", "web") not in look(rows)


# --- reading spans -----------------------------------------------------------


def test_a_span_that_was_stored_twice_counts_once() -> None:
    rows = shop()
    assert summary(rows + rows[: len(rows) // 2]) == summary(rows)


def test_an_internal_call_that_lost_its_parent_is_not_a_way_in() -> None:
    rows: Rows = []
    for n, (t, at, _) in enumerate(requests()):
        rows.append(span(t, "root", "web", parent="load-generator", at=at, ms=30, route="GET /"))
        rows += served(t, "call", "web", "cart", at=at, ms=20)
        if n % 10 == 0:
            rows[-1]["parent_id"] = "lost"
    assert [(r.service, r.route) for r in summary(rows).routes] == [("web", "GET /")]


def test_the_split_by_version_says_whose_failures_it_counts() -> None:
    rows: Rows = []
    for t, at, bad in requests():
        rows.append(span(t, "root", "checkout", at=at, ms=50, error=bad, version="2.0" if bad else "1.0"))
        rows.append(
            span(
                t,
                "call",
                "checkout",
                parent="root",
                kind="client",
                peer="payment",
                at=at,
                ms=5,
                error=bad,
                code="14" if bad else None,
            )
        )
    text = look(rows).text("version", "checkout")
    assert "0 of 120 requests failed inside checkout" in text


# --- an address that is not the callee's -------------------------------------

REGISTERED: Known = {"payment": ("payment:50051",), "cart": ("cart:7070",)}


def charge(trace: str, at: float, address: str, *, works: bool | None) -> Rows:
    """Checkout calls payment somewhere. Payment answers if that is the right place."""
    call = span(trace, "call", "checkout", parent="root", kind="client", peer="payment", at=at, ms=20)
    call |= {"peer_address": address, "error": None if works is None else not works}
    if works is False:
        call |= {"status_code": "14", "status_message": "connection refused"}
    answer = [] if works is False else [span(trace, "served", "payment", parent="call", at=at, ms=10)]
    return [span(trace, "root", "checkout", at=at, ms=50, error=works is False), call, *answer]


def test_a_new_address_that_works_is_a_list_nobody_updated() -> None:
    """Payment moved to another host. Naming it for that would send people to a service that is fine."""
    rows: Rows = []
    for t, at, bad in requests():
        rows += charge(t, at, "payment-b:50051" if bad else "payment:50051", works=True)
    seen = look(rows, known=REGISTERED)
    assert seen.verdict("address_mismatch", "payment", "checkout") == "context"
    assert "0 of 120 calls to it failed" in seen.text("address_mismatch", "payment", "checkout")
    assert "may be out of date" in seen.text("address_mismatch", "payment", "checkout")
    assert seen.suspects == []


def test_a_new_address_that_does_not_work_is_evidence() -> None:
    rows: Rows = []
    for t, at, bad in requests():
        rows += charge(t, at, "nowhere:50051" if bad else "payment:50051", works=not bad)
    found = look(rows, known=REGISTERED)["address_mismatch", "checkout", "payment"]
    assert (found.verdict, found.first) == ("deviating", SPEC.onset)
    assert "120 of 120 calls to it failed" in found.summary
    assert "out of date" not in found.summary


def test_a_destination_that_worked_for_a_while_is_not_a_wrong_one() -> None:
    """Payment moved, and a quarter of an hour later it broke. The new address is not what broke it."""
    rows: Rows = []
    for t, at, bad in requests():
        rows += charge(t, at, "payment-b:50051" if at >= 15 * 60 else "payment:50051", works=not bad)
    seen = look(rows, known=REGISTERED)
    assert seen.verdict("address_mismatch", "payment", "checkout") == "context"
    assert seen.verdict("call_errors", "payment", "checkout") == "deviating"
    assert seen.suspects[0] == "payment"


def test_only_the_address_that_does_not_work_is_held_against_the_connection() -> None:
    """Payment has six more that nobody registered, and each of them is used more often."""
    rows: Rows = []
    for n, (t, at, bad) in enumerate(requests(per_minute=24)):
        fails = bad and n % 4 == 0
        rows += charge(t, at, "nowhere:50051" if fails else f"payment-{n % 6}:50051", works=not fails)
    seen = look(rows, known=REGISTERED)
    assert seen.verdict("address_mismatch", "payment", "checkout") == "deviating"
    assert "nowhere:50051" in seen.text("address_mismatch", "payment", "checkout")
    assert "payment-1:50051" not in seen.text("address_mismatch", "payment", "checkout")


def test_an_address_is_new_only_where_there_were_calls_before_it() -> None:
    rows = [r for t, at, bad in requests() if bad for r in charge(t, at, "nowhere:50051", works=False)]
    assert look(rows, known=REGISTERED).verdict("address_mismatch", "payment", "checkout") == "context"


def test_an_address_whose_calls_recorded_no_status_is_not_said_to_work() -> None:
    rows: Rows = []
    for t, at, bad in requests():
        rows += charge(t, at, "nowhere:50051" if bad else "payment:50051", works=None)
    seen = look(rows, known=REGISTERED)
    assert seen.verdict("address_mismatch", "payment", "checkout") == "context"
    assert "not recorded" in seen.text("address_mismatch", "payment", "checkout")


def test_an_address_that_is_out_of_use_again_explains_nothing() -> None:
    """A mistake that was made and undone ten minutes before the alert."""
    rows: Rows = []
    for t, at, _ in requests():
        mistake = 15 * 60 <= at < 20 * 60
        rows += charge(t, at, "nowhere:50051" if mistake else "payment:50051", works=not mistake)
    seen = look(rows, known=REGISTERED)
    assert seen.verdict("address_mismatch", "payment", "checkout") == "context"
    assert "not dialled since the alert" in seen.text("address_mismatch", "payment", "checkout")


def answered(address: str, by: str, *, since: float, says: str) -> Rows:
    """From some time on, checkout dials ``address`` for payment. Whoever is there answers with an error."""
    rows: Rows = []
    for t, at, _ in requests():
        rows += served(f"{t}-cart", "call", "web", "cart", at=at, ms=10)
        if at < since:
            rows += charge(t, at, "payment:50051", works=True)
            continue
        rows += charge(t, at, address, works=False)
        rows.append(span(t, "answer", by, parent="call", at=at, ms=5, error=True, message=says))
    return rows


def test_a_service_that_gets_requests_meant_for_another_one_is_not_to_blame() -> None:
    seen = look(answered("cart:7070", "cart", since=30 * 60, says="unknown service"), known=REGISTERED)
    assert seen.verdict("own_errors", "cart") == "healthy"
    assert seen.verdict("call_errors", "payment", "checkout") == "deviating"
    assert seen.verdict("address_mismatch", "payment", "checkout") == "deviating"
    assert seen.suspects[0] == "payment"
    assert "cart" not in seen.suspects


def test_a_service_answers_for_its_errors_wherever_it_is_reached() -> None:
    rows = answered("payment-b:50051", "payment", since=30 * 60, says="card reader offline")
    seen = look(rows, known=REGISTERED)
    assert seen.verdict("own_errors", "payment") == "deviating"
    assert seen.verdict("call_errors", "payment", "checkout") == "healthy"


@pytest.mark.parametrize("known", [REGISTERED, {}, {"payment": ()}])
def test_a_service_that_was_reached_on_purpose_answers_for_its_errors(known: Known) -> None:
    """A canary answers at payment's address under its own name. Without a list, no address is wrong."""
    rows: Rows = []
    for t, at, bad in requests():
        failed = {"error": bad, "message": "bad build" if bad else None}
        said = {"address": "payment:50051", "inside": failed, **failed}
        call, answer = served(t, "call", "checkout", "payment", at=at, ms=10, **said)
        rows += [span(t, "root", "checkout", at=at, ms=50, **failed), call, answer | {"service": "canary"}]
    seen = look(rows, known=known)
    assert seen.verdict("own_errors", "canary") == "deviating"
    assert seen.verdict("call_errors", "payment", "checkout") == "healthy"


def test_a_proxy_is_on_the_way_and_not_the_wrong_place() -> None:
    rows: Rows = []
    for t, at, bad in requests():
        failed = {"error": bad, "message": "no funds" if bad else None}
        rows.append(span(t, "root", "checkout", at=at, ms=50, **failed))
        for n, (name, kind) in enumerate(
            (("checkout", "client"), ("proxy", "server"), ("proxy", "client"), ("payment", "server"))
        ):
            to = {"peer": "payment", "address": "proxy:80"} if kind == "client" else {}
            parent = f"{n - 1}" if n else "root"
            rows.append(span(t, f"{n}", name, parent=parent, kind=kind, at=at, ms=20 - n, **to, **failed))
    seen = look(rows, known=REGISTERED)
    assert seen.verdict("call_errors", "payment", "checkout") == "healthy", "payment itself answered"
    assert seen.verdict("own_errors", "payment") == "deviating"
    assert seen.verdict("own_errors", "proxy") == "healthy"
