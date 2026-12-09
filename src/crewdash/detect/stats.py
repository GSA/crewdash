"""Robust statistics for the Tier 2 and Tier 3 baselines.

* Modified z-score ``(x - median) / (1.4826 * MAD)`` (Iglewicz and Hoaglin),
  with a scale floor so a near-constant baseline cannot turn a tiny change
  into an alert.
* EWMA and one-sided CUSUM over a series of standardized scores, for slow
  drift.
* Jensen-Shannon divergence (base 2, so it lies in [0, 1]) for DET-23.
* Nearest-rank percentiles and add-one-smoothed Markov probabilities.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

MAD_SCALE: Final[float] = 1.4826
"""Scale that makes the MAD a consistent estimator of sigma for normal data."""


def median(values: Sequence[float]) -> float:
    """Return the median of a non-empty sequence."""
    if not values:
        raise ValueError("median of an empty sequence")
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[mid])
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def mad(values: Sequence[float]) -> float:
    """Return the median absolute deviation from the median."""
    centre = median(values)
    return median([abs(v - centre) for v in values])


@dataclass(frozen=True)
class Baseline:
    """Centre and robust scale of a baseline sample."""

    centre: float
    scale: float
    size: int

    def zscore(self, value: float) -> float:
        """Return the modified z-score of ``value`` against this baseline."""
        if self.scale <= 0.0:
            return 0.0 if value == self.centre else math.inf
        return (value - self.centre) / self.scale


def baseline(
    values: Sequence[float],
    *,
    floor_abs: float = 0.0,
    floor_fraction: float = 0.0,
) -> Baseline:
    """Return the robust baseline of ``values``.

    The scale is ``1.4826 * MAD``, raised to at least ``floor_abs`` and to at
    least ``floor_fraction * |median|``.
    """
    centre = median(values)
    scale = max(MAD_SCALE * mad(values), floor_abs, floor_fraction * abs(centre))
    return Baseline(centre=centre, scale=scale, size=len(values))


def modified_z(value: float, values: Sequence[float], **floors: float) -> float:
    """Return the modified z-score of ``value`` against ``values``."""
    return baseline(values, **floors).zscore(value)


def ewma(scores: Sequence[float], lam: float) -> float:
    """Return the final EWMA of a standardized series (start at 0)."""
    if not 0.0 < lam <= 1.0:
        raise ValueError("ewma lambda must be in (0, 1]")
    level = 0.0
    for score in scores:
        level = lam * score + (1.0 - lam) * level
    return level


def ewma_limit(lam: float, width: float) -> float:
    """Return the asymptotic EWMA control limit for unit-variance scores."""
    return width * math.sqrt(lam / (2.0 - lam))


def cusum(scores: Sequence[float], k: float) -> float:
    """Return the final upper one-sided CUSUM statistic of a standardized series."""
    level = 0.0
    for score in scores:
        level = max(0.0, level + score - k)
    return level


def percentile(values: Sequence[float], q: float) -> float:
    """Return the nearest-rank percentile ``q`` (0-100) of a non-empty sequence."""
    if not values:
        raise ValueError("percentile of an empty sequence")
    ordered = sorted(values)
    rank = max(1, math.ceil(q / 100.0 * len(ordered)))
    return float(ordered[min(rank, len(ordered)) - 1])


def jensen_shannon(p: Mapping[str, float], q: Mapping[str, float]) -> float:
    """Return the base-2 Jensen-Shannon divergence of two count distributions."""
    total_p = sum(p.values())
    total_q = sum(q.values())
    if total_p <= 0 or total_q <= 0:
        return 0.0
    keys = set(p) | set(q)
    divergence = 0.0
    for key in keys:
        pk = p.get(key, 0.0) / total_p
        qk = q.get(key, 0.0) / total_q
        mk = (pk + qk) / 2.0
        if pk > 0:
            divergence += 0.5 * pk * math.log2(pk / mk)
        if qk > 0:
            divergence += 0.5 * qk * math.log2(qk / mk)
    return max(0.0, min(1.0, divergence))


def markov_probability(
    counts: Mapping[tuple[str, str], int],
    vocabulary: int,
    source: str,
    target: str,
    smoothing: float = 1.0,
) -> float:
    """Return the add-``smoothing`` transition probability ``source -> target``."""
    outgoing = sum(n for (a, _b), n in counts.items() if a == source)
    size = max(vocabulary, 1)
    return (counts.get((source, target), 0) + smoothing) / (outgoing + smoothing * size)
