"""Colour tokens, status roles, and status glyphs of the dashboard template.

Origin: clubhouse/dashboard_template. The colour values are copied from its
``assets/dashboard.css`` (``:root`` for light, ``:root[data-theme="dark"]`` for
dark) and the status roles and glyphs from its ``assets/charts.js``. The
template validated this palette for contrast and colour-vision deficiency, so
the values stay exactly as written there. Status roles keep one meaning in both
modes and never double as a series colour, and every status is also shown as a
glyph and a word, so colour never carries it alone.

The crew-dash vocabularies (session states, tool outcomes, pipeline-health
statuses, detection statuses and severities) are mapped onto the template's
roles and glyphs below the template's own entries.

The module holds data only and has no Streamlit dependency.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

# Light mode: ``:root`` in assets/dashboard.css (clubhouse/dashboard_template).
_LIGHT: Final[dict[str, str]] = {
    "surface-1": "#fcfcfb",
    "plane": "#f9f9f7",
    "text-primary": "#0b0b0b",
    "text-secondary": "#52514e",
    "text-muted": "#898781",
    "grid": "#e1e0d9",
    "axis": "#c3c2b7",
    "border": "rgba(11, 11, 11, 0.10)",
    "accent": "#2a78d6",
    "muted-mark": "#898781",
    "ord-1": "#86b6ef",
    "ord-2": "#5598e7",
    "ord-3": "#2a78d6",
    "ord-4": "#184f95",
    "status-good": "#0ca30c",
    "status-warning": "#fab219",
    "status-serious": "#ec835a",
    "status-critical": "#d03b3b",
}

# Dark mode: ``:root[data-theme="dark"]`` in assets/dashboard.css. Tokens the
# dark block does not redefine (muted-mark and the status scale) keep their
# light values, as the CSS cascade does.
_DARK_OVERRIDES: Final[dict[str, str]] = {
    "surface-1": "#1a1a19",
    "plane": "#0d0d0d",
    "text-primary": "#ffffff",
    "text-secondary": "#c3c2b7",
    "text-muted": "#898781",
    "grid": "#2c2c2a",
    "axis": "#383835",
    "border": "rgba(255, 255, 255, 0.10)",
    "accent": "#3987e5",
    "ord-1": "#184f95",
    "ord-2": "#256abf",
    "ord-3": "#3987e5",
    "ord-4": "#6da7ec",
}

LIGHT: Final[Mapping[str, str]] = MappingProxyType(dict(_LIGHT))
DARK: Final[Mapping[str, str]] = MappingProxyType({**_LIGHT, **_DARK_OVERRIDES})
PALETTES: Final[Mapping[str, Mapping[str, str]]] = MappingProxyType(
    {"light": LIGHT, "dark": DARK}
)
MODES: Final[tuple[str, ...]] = ("light", "dark")
ORDINAL_STEPS: Final[int] = 4
DEFAULT_ROLE: Final[str] = "muted-mark"
DEFAULT_GLYPH: Final[str] = "○"

# One row per status: (status key, colour role, glyph). Rows rather than two
# parallel dicts keep each status's role and glyph together.
#
# STATUS_ROLE and STATUS_GLYPH in assets/charts.js (clubhouse/dashboard_template).
_TEMPLATE_STATUSES: Final[tuple[tuple[str, str, str], ...]] = (
    ("done", "status-good", "●"),
    ("complete", "status-good", "●"),
    ("pass", "status-good", "●"),
    ("running", "accent", "▶"),
    ("active", "accent", "▶"),
    ("pending", "muted-mark", "○"),
    ("queued", "muted-mark", "○"),
    ("skipped", "muted-mark", "◌"),
    ("blocked", "status-serious", "■"),
    ("warn", "status-warning", "▲"),
    ("pass_with_notes", "status-warning", "▲"),
    ("failed", "status-critical", "✕"),
    ("error", "status-critical", "✕"),
)

# crew-dash vocabularies mapped onto the template's roles and glyphs: graph
# node statuses (contracts/graph.schema.json), session states, pipeline-health
# statuses, detection statuses (OCSF captions, unverified) and severities.
_EXTRA_STATUSES: Final[tuple[tuple[str, str, str], ...]] = (
    ("success", "status-good", "●"),
    ("ok", "status-good", "●"),
    ("healthy", "status-good", "●"),
    ("resolved", "status-good", "●"),
    ("ended", "muted-mark", "●"),
    ("starting", "accent", "▶"),
    ("in_progress", "accent", "▶"),
    ("idle", "muted-mark", "○"),
    ("new", "muted-mark", "○"),
    ("unknown", "muted-mark", "○"),
    ("stopped", "muted-mark", "◌"),
    ("suppressed", "muted-mark", "◌"),
    ("denied", "status-serious", "■"),
    ("failure", "status-critical", "✕"),
    ("unhealthy", "status-critical", "✕"),
    ("info", "muted-mark", "○"),
    ("low", "status-warning", "▲"),
    ("medium", "status-serious", "■"),
    ("high", "status-critical", "✕"),
)
_STATUSES: Final[tuple[tuple[str, str, str], ...]] = (
    *_TEMPLATE_STATUSES,
    *_EXTRA_STATUSES,
)

STATUS_ROLE: Final[Mapping[str, str]] = MappingProxyType(
    {name: role for name, role, _glyph in _STATUSES}
)
STATUS_GLYPH: Final[Mapping[str, str]] = MappingProxyType(
    {name: glyph for name, _role, glyph in _STATUSES}
)


def ordinal_color(palette: Mapping[str, str], index: int, count: int) -> str:
    """Return the ordinal-ramp colour of item ``index`` of ``count``.

    Mirrors ``CH.ordinalColor`` in the template's charts.js, including
    JavaScript's round-half-up, so the same item gets the same ramp step.
    """
    if count <= 1:
        step = 0
    else:
        step = math.floor((index / (count - 1)) * (ORDINAL_STEPS - 1) + 0.5)
    step = min(max(step, 0), ORDINAL_STEPS - 1)
    return palette[f"ord-{step + 1}"]


def role_color(palette: Mapping[str, str], status_key: str) -> str:
    """Return the colour of a normalized status key in ``palette``."""
    return palette[STATUS_ROLE.get(status_key, DEFAULT_ROLE)]
