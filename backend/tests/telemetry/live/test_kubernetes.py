"""What was changed, from the ReplicaSets and events of a cluster."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from sre_agent.telemetry.backend import ChangeData, SourceUnavailable
from sre_agent.telemetry.live import kubernetes as module
from sre_agent.telemetry.live.kubernetes import Kubernetes, KubernetesSettings
from sre_agent.telemetry.live.names import Names
from tests.telemetry.live.sources import SHOP, START, Fake

REVISION = "deployment.kubernetes.io/revision"
DAY = 86_400


def stamp(at: int) -> str:
    return datetime.fromtimestamp(START + at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def replica_set(
    deployment: str,
    revision: int | str,
    *,
    at: int = 0,
    image: str = "ghcr.io/shop/demo:1.0",
    env: Mapping[str, Any] | None = None,
    earlier: str | None = None,  # the revisions it served as before
    noted: int | None = None,  # when the controller last wrote the revision
    labels: Mapping[str, str] | None = None,
    annotations: Mapping[str, str] | None = None,
    more: list[dict[str, Any]] | None = None,  # containers beside the main one
    init: list[dict[str, Any]] | None = None,
    pod: Mapping[str, Any] | None = None,
    **container: Any,
) -> dict[str, Any]:
    main = {
        "name": deployment,
        "image": image,
        "env": [{"name": name, "value": value} for name, value in (env or {}).items()],
        "imagePullPolicy": "IfNotPresent",
        **container,
    }
    writes = [{"manager": "kubelet", "subresource": "status", "time": stamp(DAY), "fieldsV1": {}}]
    if noted is not None:
        fields = {"f:metadata": {"f:annotations": {f"f:{REVISION}": {}}}, "f:spec": {"f:replicas": {}}}
        writes.append({"manager": "kube-controller-manager", "time": stamp(noted), "fieldsV1": fields})
    owner = {"apiVersion": "apps/v1", "kind": "Deployment", "name": deployment, "uid": f"uid-{deployment}"}
    return {
        "metadata": {
            "name": f"{deployment}-{revision}",
            "creationTimestamp": stamp(at),
            "annotations": {
                REVISION: str(revision),
                "kubernetes.io/change-cause": "turned on paymentFailure",
                **({f"{REVISION}-history": earlier} if earlier else {}),
            },
            "ownerReferences": [{**owner, "controller": True}],
            "managedFields": writes,
        },
        "spec": {
            "replicas": 1,
            "template": {
                "metadata": {
                    "labels": {"pod-template-hash": f"hash-{revision}", **(labels or {})},
                    "annotations": dict(annotations or {}),
                },
                "spec": {
                    "containers": [main, *(more or [])],
                    "restartPolicy": "Always",
                    **({"initContainers": init} if init else {}),
                    **(pod or {}),
                },
            },
        },
    }


def scaled(deployment: str, message: str, *, at: int) -> dict[str, Any]:
    return {
        "metadata": {"name": "x", "uid": f"event-{at}", "creationTimestamp": stamp(at)},
        "involvedObject": {"kind": "Deployment", "name": deployment, "uid": f"uid-{deployment}"},
        "reason": "ScalingReplicaSet",
        "message": message,
        "lastTimestamp": stamp(at),
        "count": 1,
    }


class Cluster(Fake):
    def __init__(self, *objects: dict[str, Any], page: int = 500, **settings: Any) -> None:
        super().__init__(self._list, **settings)
        self.objects = {
            "replicasets": [o for o in objects if "spec" in o],
            "events": [o for o in objects if "reason" in o],
        }
        self.page = page

    def _list(self, asked: dict[str, str]) -> Any:
        items = self.objects[self.requests[-1].url.path.rsplit("/", 1)[1]]
        first = int(asked.get("continue", 0))
        rest = {"continue": str(first + self.page)} if first + self.page < len(items) else {}
        return {"metadata": {"resourceVersion": "7", **rest}, "items": items[first : first + self.page]}


async def read(fake: Fake, *services: str, start: int = -DAY, end: int = DAY) -> ChangeData:
    adapter = Kubernetes(fake.source, Names(SHOP), "otel-demo")
    return await adapter.changes(services or SHOP.names, START + start, START + end)


async def said(*objects: dict[str, Any], since: int = 1) -> list[tuple[int, str, str, str | None]]:
    """Changes after ``since``, oldest first: when, kind, summary, version."""
    rows = (await read(Cluster(*objects), start=since)).frame.sort("at", "change_id").iter_rows(named=True)
    return [(r["at"] - START, r["kind"], r["summary"], r["version"]) for r in rows]


async def test_a_new_image_is_a_deploy() -> None:
    fake = Cluster(
        replica_set("payment", 1, image="ghcr.io/shop/demo:3.2.0-payment"),
        replica_set("payment", 2, image="ghcr.io/shop/demo:3.2.1-payment", at=600),
    )
    data = await read(fake, "payment", start=1)
    assert data.coverage == "recorded"
    assert data.frame.to_dicts() == [
        {
            "at": START + 600,
            "service": "payment",
            "kind": "deploy",
            "summary": "image 3.2.0-payment → 3.2.1-payment",
            "version": "3.2.1-payment",
            "change_id": "payment@2/uid-payment",
        }
    ]


async def test_what_follows_from_a_new_image_is_not_a_change_of_its_own() -> None:
    def version(number: str) -> dict[str, Any]:
        return {
            "image": f"shop:{number}",
            "labels": {"app.kubernetes.io/version": number, "helm.sh/chart": f"demo-{number}"},
        }

    follows = {"OTEL_RESOURCE_ATTRIBUTES": "service.version=2", "VERSION": "2"}
    assert await said(
        replica_set("cart", 1, **version("1"), env={"OTEL_RESOURCE_ATTRIBUTES": "service.version=1"}),
        replica_set("cart", 2, **version("2"), env=follows, at=60),
        replica_set("cart", 3, **version("3"), env={"POOL_SIZE": "5"}, at=120),
    ) == [
        (60, "deploy", "image 1 → 2", "2"),
        (120, "deploy", "image 2 → 3, also changed: POOL_SIZE", "3"),
    ]


async def test_settings_are_named_and_their_values_never_shown() -> None:
    [(_, kind, summary, version)] = await said(
        replica_set("payment", 1, env={"DB_PASSWORD": "hunter2", "PORT": "8080"}, args=["--slow"]),
        replica_set("payment", 2, env={"DB_PASSWORD": "swordfish", "PORT": "8080"}, args=["--fast"], at=60),
    )
    assert (kind, summary, version) == ("config", "changed DB_PASSWORD, args", None)


async def test_the_order_of_settings_does_not_matter() -> None:
    [(_, kind, summary, _)] = await said(
        replica_set("payment", 1, env={"A": "1", "B": "2"}),
        replica_set("payment", 2, env={"B": "2", "A": "1"}, at=60),
    )
    assert (kind, summary) == ("restart", "restarted with the same image and settings")


@pytest.mark.parametrize(
    ("change", "summary"),
    [
        ({"pod": {"volumes": [{"name": "config"}]}}, "changed volumes"),
        ({"annotations": {"checksum/config": "9f"}}, "changed annotation checksum/config"),
        ({"more": [{"name": "proxy", "image": "envoy:1"}]}, "changed container proxy"),
        ({"init": [{"name": "migrate", "image": "shop:1"}]}, "changed container migrate"),
        ({"env": {f"V{i}": "1" for i in range(8)}}, "changed V0, V1, V2, V3, V4, V5 and 2 more"),
    ],
)
async def test_anything_else_in_the_template_is_a_config_change(change: dict[str, Any], summary: str) -> None:
    changes = await said(replica_set("cart", 1), replica_set("cart", 2, at=60, **change))
    assert changes == [(60, "config", summary, None)]


async def test_a_container_beside_the_main_one_is_named() -> None:
    def beside(image: str, level: str) -> list[dict[str, Any]]:
        return [{"name": "proxy", "image": image, "env": [{"name": "LEVEL", "value": level}]}]

    assert await said(
        replica_set("cart", 1, more=beside("envoy:1", "info")),
        replica_set("cart", 2, more=beside("envoy:2", "info"), at=60),
        replica_set("cart", 3, more=beside("envoy:2", "debug"), at=120),
    ) == [
        (60, "deploy", "image of proxy 1 → 2", "1.0"),
        (120, "config", "changed LEVEL of proxy", None),
    ]


async def test_a_restart_is_not_a_change_of_settings() -> None:
    restarted = {"kubectl.kubernetes.io/restartedAt": "2023-11-14T22:15:00Z"}
    assert await said(replica_set("cart", 1), replica_set("cart", 2, at=60, annotations=restarted)) == [
        (60, "restart", "restarted with the same image and settings", None)
    ]


async def test_a_rollback_is_found_on_the_version_it_went_back_to() -> None:
    """The old ReplicaSet is used again and keeps the day it was created."""
    old = replica_set("payment", 3, earlier="1", at=-7200, image="shop:1", noted=900)
    new = replica_set("payment", 2, at=600, image="shop:2")
    assert await said(old, new) == [
        (600, "deploy", "image 1 → 2", "2"),
        (900, "deploy", "image 2 → 1 (a rollback, at this time or earlier)", "1"),
    ]


async def test_a_rollback_is_no_later_than_what_came_after_it() -> None:
    """The controller also writes to an old ReplicaSet when it scales it down."""
    a = replica_set("payment", 3, earlier="1", at=-7200, image="shop:1", noted=5000)
    b, c = (replica_set("payment", r, at=at, image=f"shop:{r}") for r, at in ((2, 600), (4, 1200)))
    assert [(at, version) for at, _, _, version in await said(a, b, c)] == [
        (600, "2"),
        (1200, "1"),
        (1200, "4"),
    ]


async def test_a_rollback_without_a_time_is_left_out_and_logged(caplog: pytest.LogCaptureFixture) -> None:
    a = replica_set("payment", 5, earlier="1,3", at=-7200, image="shop:1", noted=900)
    b = replica_set("payment", 4, earlier="2", at=600, image="shop:2")
    with caplog.at_level(logging.WARNING):
        changes = await said(a, b)
    assert [at for at, *_ in changes] == [600, 900]  # revisions 2 and 5
    assert [r.getMessage() for r in caplog.records] == [
        "it is not known when revision 4 of payment was rolled back to",
        "it is not known when revision 3 of payment was rolled back to",
    ]


async def test_revisions_are_numbers() -> None:
    changes = await said(
        *(replica_set("cart", r, at=r * 60, image=f"shop:{r}") for r in (10, 9, 11)), since=600
    )
    assert [summary for _, _, summary, _ in changes] == ["image 9 → 10", "image 10 → 11"]


async def test_what_is_no_longer_kept_is_not_guessed() -> None:
    assert await said(
        replica_set("cart", 1, at=5, image="shop:1"),
        replica_set("payment", 4, at=10, image="shop:4"),
        replica_set("payment", 7, at=60, image="host:5000/shop@sha256:0123456789abcdef"),
    ) == [
        (5, "deploy", "image 1 (the first version)", "1"),
        (10, "deploy", "image 4 (what ran before it is no longer known)", "4"),
        (
            60,
            "deploy",
            "image sha256:0123456789ab (what ran before it is no longer known)",
            "sha256:0123456789ab",
        ),
    ]


async def test_the_same_tag_from_another_place_is_a_deploy() -> None:
    [(_, kind, summary, version)] = await said(
        replica_set("cart", 1, image="ghcr.io/shop/cart:1"), replica_set("cart", 2, image="me/cart:1", at=60)
    )
    assert (kind, summary, version) == ("deploy", "image 1 is now taken from me/cart:1", "1")


ROLLOUT = (replica_set("cart", 1, at=-DAY * 2, image="shop:1"), replica_set("cart", 2, at=60, image="shop:2"))


@pytest.mark.parametrize(
    ("message", "at", "summary"),
    [
        ("Scaled up replica set cart-2 from 1 to 3", 1200, "scaled from 1 to 3 replicas"),
        ("Scaled up replica set cart-2 to 3 from 1", 1200, "scaled from 1 to 3 replicas"),  # before 1.32
        ("Scaled down replica set cart-2 from 3 to 1", 90, "scaled from 3 to 1 replicas"),
        ("Scaled down replica set cart-1 from 1 to 0", 30, "scaled from 1 to 0 replicas"),
        ("Scaled up replica set cart-2 to 3", 1200, "scaled to 3 replicas"),
        (
            "(combined from similar events): Scaled down replica set cart-2 from 5 to 4",
            1200,
            "scaled from 5 to 4 replicas",
        ),
    ],
)
async def test_a_change_of_replicas(message: str, at: int, summary: str) -> None:
    changes = await said(*ROLLOUT, scaled("cart", message, at=at))
    assert (at, "scale", summary, None) in changes
    assert len(changes) == 2


@pytest.mark.parametrize(
    ("message", "at"),
    [
        ("Scaled up replica set cart-2 from 0 to 1", 60),
        ("Scaled up replica set cart-2 from 1 to 3", 300),
        ("Scaled down replica set cart-1 from 3 to 0", 320),
        ("Scaled down replica set gone-1 from 3 to 0", 320),
        ("Paused deployment", 1200),
    ],
)
async def test_a_rollout_is_not_a_change_of_replicas_as_well(message: str, at: int) -> None:
    changes = await said(*ROLLOUT, scaled("cart", message, at=at))
    assert changes == [(60, "deploy", "image 1 → 2", "2")]


async def test_the_fault_switches_leave_no_trace() -> None:
    wait = [{"name": "wait-for-flagd", "image": "busybox:1", "command": ["nc", "flagd"]}]
    fake = Cluster(
        replica_set("flagd", 1),
        replica_set("flagd", 2, image="flagd:2", at=60),
        replica_set("payment", 1),
        replica_set("payment", 2, env={"FLAGD_HOST": "flagd", "FLAG_FILE": "x"}, at=60),
        replica_set("cart", 1),
        replica_set("cart", 2, init=wait, at=60),
        replica_set("checkout", 1),
        replica_set("checkout", 2, image="shop:feature-flag-on", at=60),
        replica_set("frontend", 1),
        replica_set("frontend", 2, env={"OPENFEATURE_URL": "x", "PORT": "1"}, at=60),
        scaled("flagd", "Scaled down replica set flagd-2 from 1 to 0", at=900),
    )
    frame = (await read(fake, start=1)).frame.sort("service")
    assert frame.select("service", "summary", "version").rows() == [
        ("cart", "pod template changed", None),
        ("checkout", "pod template changed", None),
        ("frontend", "changed PORT", None),
        ("payment", "pod template changed", None),
    ]
    assert "paymentFailure" not in str(frame.to_dicts())  # free text that people attach to a rollout


async def test_only_the_services_and_the_window_that_were_asked_for() -> None:
    fake = Cluster(
        *(replica_set(name, 2, at=at) for name, at in (("cart", 0), ("payment", 59), ("checkout", 60))),
        replica_set("prometheus", 2, at=10),
    )
    assert (await read(fake, start=0, end=60)).frame.sort("at")["service"].to_list() == ["cart", "payment"]
    assert (await read(fake, "cart", start=0, end=60)).frame["service"].to_list() == ["cart"]


async def test_what_no_deployment_made_is_left_out() -> None:
    alone, other = replica_set("cart", 1), replica_set("cart", 2, at=60)
    alone["metadata"]["ownerReferences"] = []
    other["metadata"]["ownerReferences"][0]["kind"] = "Rollout"
    assert (await read(Cluster(alone, other))).frame.is_empty()


async def test_a_cluster_without_changes_is_an_answer() -> None:
    data = await read(Cluster())
    assert (data.coverage, data.frame.height) == ("recorded", 0)


async def test_every_page_is_read() -> None:
    fake = Cluster(*(replica_set("cart", r, at=r, image=f"shop:{r}") for r in range(1, 6)), page=2)
    assert (await read(fake)).frame.height == 5
    asked = [a for a, r in zip(fake.asked, fake.requests, strict=True) if r.url.path.endswith("sets")]
    assert asked == [{"limit": "500"}, *({"limit": "500", "continue": str(n)} for n in (2, 4))]


async def test_a_namespace_that_never_ends_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "MAX_PAGES", 2)
    monkeypatch.setattr(module, "PAGE", 2)
    with pytest.raises(SourceUnavailable, match="keeps more than 4 replicasets"):
        await read(Cluster(*(replica_set("cart", r) for r in range(1, 6)), page=2))


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, "source_refused"),
        (403, "source_refused"),
        (410, "source_unavailable"),
        (429, "source_unavailable"),
    ],
)
@pytest.mark.parametrize("what", ["replicasets", "events"])
async def test_what_may_not_be_read_is_never_no_changes(what: str, status: int, code: str) -> None:
    cluster = Cluster(replica_set("cart", 1))

    def answer(asked: dict[str, str]) -> Any:
        denied = fake.requests[-1].url.path.endswith(what)
        cluster.requests.append(fake.requests[-1])
        return httpx.Response(status, json={"kind": "Status"}) if denied else cluster._list(asked)

    fake = Fake(answer)
    with pytest.raises(SourceUnavailable) as e:
        await read(fake)
    assert e.value.code == code


async def test_two_lists_in_one_namespace_are_all_that_is_asked_for(tmp_path: Path) -> None:
    token = tmp_path / "token"
    token.write_text("abc\n")
    fake = Cluster(token_file=str(token))
    await read(fake)
    assert {(r.method, r.url.path, r.headers["authorization"]) for r in fake.requests} == {
        ("GET", "/base/apis/apps/v1/namespaces/otel-demo/replicasets", "Bearer abc"),
        ("GET", "/base/api/v1/namespaces/otel-demo/events", "Bearer abc"),
    }
    [events] = [asked for asked in fake.asked if "fieldSelector" in asked]
    assert events["fieldSelector"] == "involvedObject.kind=Deployment,reason=ScalingReplicaSet"


def test_the_namespace_is_a_name_and_never_a_path() -> None:
    assert KubernetesSettings.model_validate({"namespace": "otel-demo"}).api is None
    for namespace in ("", "a/b", "../kube-system", "a?x=1", "-a", "a-", "A", "a" * 64):
        with pytest.raises(ValidationError):
            KubernetesSettings.model_validate({"namespace": namespace})
