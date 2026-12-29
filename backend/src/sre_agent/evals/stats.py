"""Statistics fixed by SPEC §11.5. Standard library only, so results do not move with numpy."""

from __future__ import annotations

import math
import random
from collections import defaultdict
from collections.abc import Hashable, Sequence
from dataclasses import dataclass

Z95 = 1.959963984540054
BOOTSTRAP_RESAMPLES = 2000
BOOTSTRAP_SEED = 20261230


def wilson(successes: int, n: int, z: float = Z95) -> tuple[float, float]:
    """Wilson score interval for a binomial proportion."""
    if n <= 0 or not 0 <= successes <= n:
        raise ValueError(f"need 0 <= successes <= n and n > 0, got {successes}/{n}")
    p = successes / n
    z2 = z * z
    denom = 1 + z2 / n
    centre = (p + z2 / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n)) / denom
    # The bounds are exact at the ends; clamp away the last bit of floating-point noise.
    low = 0.0 if successes == 0 else max(0.0, centre - half)
    high = 1.0 if successes == n else min(1.0, centre + half)
    return low, high


def p95(values: Sequence[float]) -> float:
    """The ``ceil(0.95 n)``-th ordered value, the convention shared across the sibling projects."""
    if not values:
        raise ValueError("p95 of an empty sample is undefined")
    ordered = sorted(values)
    # Integer arithmetic: 0.95 * 20 is 19.000000000000004 in floats, which would round up to 20.
    rank = -(-95 * len(ordered) // 100)
    return ordered[rank - 1]


def mcnemar_exact(only_a: int, only_b: int) -> float:
    """Two-sided exact McNemar p-value from the two discordant counts."""
    n = only_a + only_b
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, k) for k in range(min(only_a, only_b) + 1))
    return min(1.0, 2 * tail / 2**n)


@dataclass(frozen=True, slots=True)
class PairedInterval:
    difference: float
    low: float
    high: float
    resamples: int


def paired_bootstrap(
    a: Sequence[float],
    b: Sequence[float],
    *,
    clusters: Sequence[Hashable] | None = None,
    resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = BOOTSTRAP_SEED,
) -> PairedInterval:
    """95% percentile interval for ``mean(a) - mean(b)`` over the same cases.

    Resampling is by cluster when given: repeats of one (service, fault) group move together.
    """
    if len(a) != len(b) or not a:
        raise ValueError("both arms must cover the same cases, and at least one")
    if clusters is not None and len(clusters) != len(a):
        raise ValueError("clusters must label the same cases as the arms")
    grouped: dict[Hashable, list[float]] = defaultdict(list)
    for i, (x, y) in enumerate(zip(a, b, strict=True)):
        grouped[clusters[i] if clusters is not None else i].append(x - y)
    units = [(sum(v), len(v)) for v in grouped.values()]
    rng = random.Random(seed)  # noqa: S311 - reproducible resampling, not security
    draws: list[float] = []
    for _ in range(resamples):
        picked = rng.choices(units, k=len(units))
        draws.append(sum(s for s, _ in picked) / sum(n for _, n in picked))
    draws.sort()
    low = draws[math.floor(0.025 * (resamples - 1))]
    high = draws[math.ceil(0.975 * (resamples - 1))]
    diff = sum(s for s, _ in units) / len(a)
    return PairedInterval(difference=diff, low=low, high=high, resamples=resamples)


def cost_per_success(total_cost: float, successes: int) -> float:
    """Total spend, failures included, per correct diagnosis. Infinite when nothing was correct."""
    return math.inf if successes == 0 else total_cost / successes
