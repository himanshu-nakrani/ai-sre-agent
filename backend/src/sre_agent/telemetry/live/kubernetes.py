"""What was changed, as a Kubernetes cluster remembers it (docs/DECISIONS.md §10.4).

A deployment leaves a ReplicaSet behind for each version it ran, and two in a row show what was changed.
Settings are reported by name only, because their values hold passwords.
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, NamedTuple

import polars as pl
from pydantic import BaseModel, ConfigDict, Field

from sre_agent.telemetry.backend import ChangeData
from sre_agent.telemetry.live.names import MENTIONS_SWITCH, Names
from sre_agent.telemetry.live.source import Answer, Source, SourceSettings, together
from sre_agent.telemetry.records import CHANGES

PAGE = 500
MAX_PAGES = 10
ROLLOUT_S = 600  # the time Kubernetes gives a rollout, during which it starts the new version step by step
MAX_NAMED = 6

_REVISION = "deployment.kubernetes.io/revision"
_SCALING = "involvedObject.kind=Deployment,reason=ScalingReplicaSet"
# Since Kubernetes 1.32 it is "from 1 to 3", before that it was "to 3 from 1".
_scaled = re.compile(
    r"Scaled (?P<way>up|down) replica set (?P<name>\S+) "
    r"(?:from (?P<before>\d+) )?to (?P<after>\d+)(?: from (?P<was>\d+))?"
)
_switch = re.compile(MENTIONS_SWITCH + r"|^FLAG")
_NOT_A_CHANGE = {
    "label pod-template-hash",
    "label app.kubernetes.io/version",
    "label helm.sh/chart",
    "annotation kubectl.kubernetes.io/restartedAt",
}
_FOLLOWS_THE_IMAGE = {"OTEL_RESOURCE_ATTRIBUTES", "VERSION"}

log = logging.getLogger(__name__)


class KubernetesSettings(BaseModel):
    """Without ``api`` the shop's metrics can be read, and what was changed is not recorded."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    namespace: str = Field(pattern=r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
    api: SourceSettings | None = None


class _Whole(Answer):
    """Keeps the fields that are not listed, because any of them may be what was changed."""

    model_config = ConfigDict(extra="allow")

    @property
    def rest(self) -> dict[str, Any]:
        return self.model_extra or {}


class _Variable(_Whole):
    name: str


class _Container(_Whole):
    name: str
    image: str = ""
    env: list[_Variable] = Field(default_factory=list)

    @property
    def settings(self) -> dict[str, Any]:
        return self.rest | {variable.name: variable.rest for variable in self.env}


class _PodSpec(_Whole):
    containers: list[_Container]
    init_containers: list[_Container] = Field(default_factory=list, alias="initContainers")


class _PodMeta(Answer):
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)


class _Pod(Answer):
    metadata: _PodMeta
    spec: _PodSpec

    @property
    def containers(self) -> dict[str, _Container]:
        """The main one first."""
        return {one.name: one for one in (*self.spec.containers, *self.spec.init_containers)}

    @property
    def settings(self) -> dict[str, Any]:
        return (
            self.spec.rest
            | {f"label {name}": value for name, value in self.metadata.labels.items()}
            | {f"annotation {name}": value for name, value in self.metadata.annotations.items()}
        )

    @property
    def version(self) -> str:
        return _tag(self.spec.containers[0].image)


class _Owner(Answer):
    kind: str
    name: str
    uid: str
    controller: bool = False


class _Write(Answer):
    """Which fields one client wrote last, and when."""

    time: datetime | None = None
    subresource: str = ""
    fields: dict[str, Any] = Field(default_factory=dict, alias="fieldsV1")


class _SetMeta(Answer):
    name: str
    created: datetime = Field(alias="creationTimestamp")
    annotations: dict[str, str] = Field(default_factory=dict)
    owners: list[_Owner] = Field(default_factory=list, alias="ownerReferences")
    writes: list[_Write] = Field(default_factory=list, alias="managedFields")


class _SetSpec(Answer):
    template: _Pod


class _ReplicaSet(Answer):
    metadata: _SetMeta
    spec: _SetSpec

    @property
    def deployment(self) -> _Owner | None:
        return next((o for o in self.metadata.owners if o.controller and o.kind == "Deployment"), None)

    @property
    def revisions(self) -> list[int]:
        """Every revision it served as, oldest first. It has several if it was rolled back to."""
        notes = self.metadata.annotations
        listed = f"{notes.get(f'{_REVISION}-history', '')},{notes.get(_REVISION, '')}".split(",")
        return sorted({int(number) for number in listed if number.strip().isdecimal()})

    def began(self, revision: int) -> int | None:
        """When this became the version to run. For a rollback that is the latest time it can have been."""
        if revision == self.revisions[0]:
            return int(self.metadata.created.timestamp())
        if revision == self.revisions[-1]:
            for write in self.metadata.writes:
                noted = write.fields.get("f:metadata", {}).get("f:annotations", {})
                if write.time and not write.subresource and f"f:{_REVISION}" in noted:
                    return int(write.time.timestamp())
        return None


class _Object(Answer):
    uid: str = ""


class _EventMeta(Answer):
    uid: str
    created: datetime = Field(alias="creationTimestamp")


class _Event(Answer):
    metadata: _EventMeta
    about: _Object = Field(alias="involvedObject")
    message: str = ""
    last: datetime | None = Field(default=None, alias="lastTimestamp")

    @property
    def at(self) -> int:
        return int((self.last or self.metadata.created).timestamp())


class _More(Answer):
    token: str = Field(default="", alias="continue")


class _Page[T](Answer):
    metadata: _More
    items: list[T]


class _Rollout(NamedTuple):
    at: int
    revision: int
    now: _ReplicaSet
    before: _ReplicaSet | None  # None: the first one, or no longer kept
    again: bool


class _Said(NamedTuple):
    kind: str
    summary: str
    version: str | None = None


class Kubernetes:
    """The token only has to allow `list` on `replicasets` and `events` in the one namespace."""

    def __init__(self, source: Source, names: Names, namespace: str) -> None:
        self._source = source
        self._names = names
        self._namespace = namespace

    async def changes(self, services: Sequence[str], start: int, end: int) -> ChangeData:
        async with together() as group:
            listing = group.create_task(self._all(_Page[_ReplicaSet], "/apis/apps/v1", "replicasets"))
            scaling = group.create_task(self._all(_Page[_Event], "/api/v1", "events", fieldSelector=_SCALING))
        deployments: dict[tuple[str, str], list[_ReplicaSet]] = defaultdict(list)
        for one in listing.result():
            owner = one.deployment
            service = self._names.resolve(owner.name) if owner else None
            if owner and service and service in services:
                deployments[service, owner.uid].append(one)
        rows = []
        for (service, uid), sets in deployments.items():
            rollouts = _rollouts(service, sets)
            events = [event for event in scaling.result() if event.about.uid == uid]
            said = [
                *((r.at, _describe(r), f"{service}@{r.revision}/{uid}") for r in rollouts),
                *((at, scaled, f"{service}/{event}") for at, scaled, event in _scalings(events, rollouts)),
            ]
            rows += [(at, service, *change, key) for at, change, key in said if start <= at < end]
        return ChangeData(frame=pl.DataFrame(rows, schema=CHANGES, orient="row"))

    async def _all[T](self, kind: type[_Page[T]], group: str, what: str, **select: str) -> list[T]:
        found: list[T] = []
        after: dict[str, str] = {}
        for _ in range(MAX_PAGES):
            page = await self._source.ask(
                kind,
                "GET",
                f"{group}/namespaces/{self._namespace}/{what}",
                params={"limit": str(PAGE), **select, **after},
            )
            found += page.items
            if not page.metadata.token:
                return found
            after = {"continue": page.metadata.token}
        raise self._source.failed(f"keeps more than {MAX_PAGES * PAGE} {what} in this namespace")


def _rollouts(service: str, sets: Iterable[_ReplicaSet]) -> list[_Rollout]:
    """The revisions of one deployment, newest first."""
    served = {revision: one for one in sets for revision in one.revisions}
    out: list[_Rollout] = []
    for revision in sorted(served, reverse=True):
        one = served[revision]
        at = one.began(revision)
        if at is None:
            log.warning("it is not known when revision %d of %s was rolled back to", revision, service)
            continue
        if out:
            at = min(at, out[-1].at)
        out.append(_Rollout(at, revision, one, served.get(revision - 1), revision != one.revisions[0]))
    return out


def _scalings(events: Iterable[_Event], rollouts: Sequence[_Rollout]) -> Iterable[tuple[int, _Said, str]]:
    """Changes to the number of replicas. A rollout also scales, the old version down and the new one up."""
    for event in events:
        found = _scaled.search(event.message)
        current = next((r for r in rollouts if r.at <= event.at), None)
        if not found or not current or found["name"] != current.now.metadata.name:
            continue
        if found["way"] == "up" and event.at < current.at + ROLLOUT_S:
            continue
        before = found["before"] or found["was"]
        change = f"from {before} to {found['after']}" if before else f"to {found['after']}"
        yield event.at, _Said("scale", f"scaled {change} replicas"), event.metadata.uid


def _describe(rollout: _Rollout) -> _Said:
    now = rollout.now.spec.template
    if rollout.before is None:
        first = "the first version" if rollout.revision == 1 else "what ran before it is no longer known"
        said = _Said("deploy", f"image {now.version} ({first})", now.version)
    else:
        said = _compare(rollout.before.spec.template, now)
    if rollout.again:
        said = said._replace(summary=f"{said.summary} (a rollback, at this time or earlier)")
    if _switch.search(said.summary):
        return _Said(said.kind, "pod template changed")
    return said


def _compare(old: _Pod, new: _Pod) -> _Said:
    names = [*new.containers, *(name for name in old.containers if name not in new.containers)]
    images, settings = [], _changed(old.settings, new.settings)
    for name in names:
        before, after = old.containers.get(name), new.containers.get(name)
        if before == after:
            continue
        if before is None or after is None or _switch.search(name):
            settings.append(f"container {name}")
            continue
        of = "" if name == names[0] else f" of {name}"
        if before.image != after.image:
            images.append(f"image{of} {_replaced(before.image, after.image)}")
        settings += [f"{setting}{of}" for setting in _changed(before.settings, after.settings)]

    settings = [name for name in settings if name not in _NOT_A_CHANGE]
    if images:
        settings = [name for name in settings if name.split(" of ")[0] not in _FOLLOWS_THE_IMAGE]
    shown = [name for name in settings if not _switch.search(name)]
    listed = ", ".join(shown[:MAX_NAMED]) + (
        f" and {len(shown) - MAX_NAMED} more" if shown[MAX_NAMED:] else ""
    )
    if images:
        also = f", also changed: {listed}" if shown else ""
        return _Said("deploy", ", ".join(images) + also, new.version)
    if shown:
        return _Said("config", f"changed {listed}")
    if settings:
        return _Said("config", "pod template changed")
    return _Said("restart", "restarted with the same image and settings")


def _changed(old: Mapping[str, Any], new: Mapping[str, Any]) -> list[str]:
    return sorted(name for name in old.keys() | new.keys() if old.get(name) != new.get(name))


def _replaced(old: str, new: str) -> str:
    before, after = _tag(old), _tag(new)
    return f"{before} → {after}" if before != after else f"{after} is now taken from {new}"


def _tag(image: str) -> str:
    """The version in an image's name, or the start of its digest."""
    name, _, digest = image.partition("@")
    return name.rpartition("/")[2].partition(":")[2] or digest[:19] or "latest"
