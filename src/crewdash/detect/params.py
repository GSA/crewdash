"""Typed reads of a rule's ``params`` mapping (``detections/DET-nn.yaml``).

Every tier module reads its thresholds through these two helpers, so an unset,
null, or mistyped param falls back to the detector's own default.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


def strings(params: Mapping[str, Any], key: str, default: Iterable[str]) -> set[str]:
    """Return a list param as a set of strings, or the default when unset."""
    value = params.get(key)
    if isinstance(value, list):
        return {str(item) for item in value}
    return set(default)


def number(params: Mapping[str, Any], key: str, default: float) -> float:
    """Return a numeric param, or the default when unset or null."""
    value = params.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return float(value)
