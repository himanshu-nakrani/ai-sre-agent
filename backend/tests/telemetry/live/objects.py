"""ReplicaSets and events the way a cluster keeps them."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from tests.telemetry.live.sources import START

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
