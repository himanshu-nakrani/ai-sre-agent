"""Registered dev/locked split of RCAEval RE2-OB (SPEC §11.2).

The split was fixed before any telemetry was opened. The seed is the md5 Zenodo publishes for
``RE2-OB.zip``: a public value nobody here could have picked to get a favourable split. Groups are
(service, fault), so the three repeats of one failure always stay on the same side. Each service
contributes two groups to dev, and fault types are spread as evenly as ten groups over six allow.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from dataclasses import dataclass
from typing import Literal, get_args

SEED = "b9e23f8842c404b396ffd2becff15de4"
SERVICES = (
    "checkoutservice",
    "currencyservice",
    "emailservice",
    "productcatalogservice",
    "recommendationservice",
)
FAULTS = ("cpu", "delay", "disk", "loss", "mem", "socket")
REPEATS = (1, 2, 3)
DEV_GROUPS_PER_SERVICE = 2

SplitName = Literal["dev", "locked"]


@dataclass(frozen=True, slots=True)
class CaseRef:
    """One labelled failure. Holds the answer, so it must never reach the worker or its tools."""

    service: str
    fault: str
    repeat: int

    @property
    def case_id(self) -> str:
        key = f"{SEED}|case|{self.service}|{self.fault}|{self.repeat}"
        return "case_" + hashlib.sha256(key.encode()).hexdigest()[:12]

    @property
    def archive_dir(self) -> str:
        return f"RE2-OB/{self.service}_{self.fault}/{self.repeat}"


def _group_rank(service: str, fault: str) -> str:
    return hashlib.sha256(f"{SEED}|{service}|{fault}".encode()).hexdigest()


def _dev_groups() -> frozenset[tuple[str, str]]:
    used: Counter[str] = Counter()
    chosen: list[tuple[str, str]] = []
    for service in SERVICES:
        # Least-used fault first, then hash order, so fault types stay balanced across dev.
        ranked = sorted(FAULTS, key=lambda f, s=service: (used[f], _group_rank(s, f)))  # type: ignore[misc]
        for fault in ranked[:DEV_GROUPS_PER_SERVICE]:
            used[fault] += 1
            chosen.append((service, fault))
    return frozenset(chosen)


DEV_GROUPS = _dev_groups()


def all_cases() -> list[CaseRef]:
    return [CaseRef(s, f, r) for s in SERVICES for f in FAULTS for r in REPEATS]


def cases(name: SplitName) -> list[CaseRef]:
    if name not in get_args(SplitName):
        raise ValueError(f"unknown split {name!r}")
    want_dev = name == "dev"
    return [c for c in all_cases() if ((c.service, c.fault) in DEV_GROUPS) is want_dev]
