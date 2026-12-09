"""Plain-text helpers for the dashboard: escaping, status labels, and formats.

Labels come from untrusted ledgers and tool output. Streamlit renders Markdown
in headings, captions, metric labels, expander, tab, and link labels, so every
data string shown in one of those passes through ``md_escape`` first. It
backslash-escapes every ASCII punctuation character (CommonMark renders an
escaped punctuation character literally, so no link, image, HTML tag, colour
directive, or emoji shortcode can form) and turns control, format, and line
characters into spaces. Tables (``st.dataframe``) and chart data show values as
plain text and need no escaping. Nothing here, or anywhere in the UI, passes
``unsafe_allow_html``.

The number and time formats follow ``CH.fmt`` in the dashboard template's
charts.js (clubhouse/dashboard_template); times are shown in UTC.

The module has no Streamlit dependency.
"""

from __future__ import annotations

import math
import string
from collections.abc import Mapping
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Final

from crewdash.common.stamps import parse_iso_utc, stamp_text
from crewdash.ui.tokens import DEFAULT_GLYPH, STATUS_GLYPH

PUNCTUATION: Final[frozenset[str]] = frozenset(string.punctuation)
MAX_LABEL_CHARS: Final[int] = 300
MAX_PROSE_CHARS: Final[int] = 4000
MAX_STATUS_CHARS: Final[int] = 40
DASH: Final[str] = "—"
UNKNOWN: Final[str] = "unknown"
INVALID_STAMP: Final[str] = "invalid stamp"
ELLIPSIS: Final[str] = "…"
SEVERITIES: Final[tuple[str, ...]] = ("high", "medium", "low", "info")
"""Detection severities, most severe first (the API's ``severity`` filter values)."""
SEVERITY_BY_ID: Final[Mapping[int, str]] = MappingProxyType(
    {1: "info", 2: "low", 3: "medium", 4: "high", 5: "high", 6: "high"}
)
"""OCSF ``severity_id`` to severity; Critical (5) and Fatal (6) count as high."""
SEVERITY_BY_NAME: Final[Mapping[str, str]] = MappingProxyType(
    {"informational": "info", "critical": "high", "fatal": "high"}
)
"""OCSF severity captions that differ from the API's severity words."""


def flatten(value: object, *, limit: int = MAX_LABEL_CHARS) -> str:
    """Return ``value`` as one line of plain text, capped at ``limit`` characters.

    Control, format, and line characters become spaces. ``None`` becomes an
    empty string.
    """
    text = "" if value is None else str(value)
    if len(text) > limit:
        text = text[: max(limit - 1, 0)] + ELLIPSIS
    return "".join(ch if ch.isprintable() else " " for ch in text)


def md_escape(value: object, *, limit: int = MAX_LABEL_CHARS) -> str:
    """Return ``value`` as Markdown that renders as the same literal text."""
    return "".join(
        f"\\{ch}" if ch in PUNCTUATION else ch for ch in flatten(value, limit=limit)
    )


def status_key(status: object) -> str:
    """Return a status's normalized key ("Pass with notes" -> "pass_with_notes")."""
    return "_".join(flatten(status, limit=MAX_STATUS_CHARS).lower().split())


def status_glyph(status: object) -> str:
    """Return the template glyph of a status, or the default ring."""
    return STATUS_GLYPH.get(status_key(status), DEFAULT_GLYPH)


def status_word(status: object) -> str:
    """Return the status as a short plain word, or ``unknown`` when empty.

    Status vocabularies are plain words, so any character outside letters,
    digits, space, ``_``, ``-``, and ``.`` is dropped; the word is then safe as
    plain text and as Markdown alike.
    """
    kept = "".join(
        ch if ch.isalnum() or ch in " _-." else " "
        for ch in flatten(status, limit=MAX_STATUS_CHARS)
    )
    return " ".join(kept.split()) or UNKNOWN


def status_label(status: object) -> str:
    """Return a status as glyph plus word, so colour never carries it alone."""
    return f"{status_glyph(status)} {status_word(status)}"


def as_number(value: object) -> float | None:
    """Return a finite int or float (never a bool) as a float, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def fmt_group(value: object) -> str:
    """Return a number with thousands separators and at most two decimals."""
    number = as_number(value)
    if number is None:
        return DASH
    rounded = round(number, 2)
    if rounded.is_integer():
        return f"{int(rounded):,}"
    return f"{rounded:,.2f}".rstrip("0").rstrip(".")


def _trim(value: float) -> str:
    """Return a number rounded to one decimal, without a trailing ``.0``."""
    rounded = math.floor(value * 10 + 0.5) / 10
    return str(int(rounded)) if rounded.is_integer() else str(rounded)


def fmt_compact(value: object) -> str:
    """Return a display figure: 1,284 / 12.9K / 4.2M / 1.1B."""
    number = as_number(value)
    if number is None:
        return DASH
    size = abs(number)
    if size >= 1e9:
        return _trim(number / 1e9) + "B"
    if size >= 1e6:
        return _trim(number / 1e6) + "M"
    if size >= 1e4:
        return _trim(number / 1e3) + "K"
    return fmt_group(number)


def fmt_duration(seconds: object) -> str:
    """Return a duration: 0 -> "0s", 134 -> "2m 14s", 3780 -> "1h 03m"."""
    number = as_number(seconds)
    if number is None or number < 0:
        return DASH
    total = int(math.floor(number + 0.5))
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes:02d}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours:02d}h"


def parse_ts(value: object) -> datetime | None:
    """Return an ISO 8601 stamp as an aware UTC datetime, or None.

    ``None``, an empty string, ``"unknown"``, and unparsable text give None.
    A stamp without a zone is read as UTC.
    """
    text = stamp_text(value)
    if text is None:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return parse_iso_utc(text)


def iso(moment: datetime) -> str:
    """Return an aware datetime as an ISO 8601 UTC stamp ending in ``Z``."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def fmt_time(value: object) -> str:
    """Return a stamp as "Sep 19, 09:12 UTC".

    A missing stamp gives a dash, ``"unknown"`` stays ``unknown``, and anything
    unparsable gives ``invalid stamp`` (the raw text is never echoed).
    """
    if value is None or value == "":
        return DASH
    parsed = parse_ts(value)
    if parsed is None:
        return UNKNOWN if value == UNKNOWN else INVALID_STAMP
    return f"{parsed:%b} {parsed.day}, {parsed:%H:%M} UTC"


def fmt_time_short(value: object) -> str:
    """Return a stamp as "Oct 17 10:53" for a stat tile; the tile's help says UTC.

    Missing, ``unknown``, and unparsable stamps read as in :func:`fmt_time`.
    """
    if value is None or value == "":
        return DASH
    parsed = parse_ts(value)
    if parsed is None:
        return UNKNOWN if value == UNKNOWN else INVALID_STAMP
    return f"{parsed:%b} {parsed.day} {parsed:%H:%M}"


def seconds_between(start: object, end: object) -> float | None:
    """Return the seconds from ``start`` to ``end`` (stamps), or None."""
    first = parse_ts(start)
    last = parse_ts(end)
    if first is None or last is None:
        return None
    return (last - first).total_seconds()


def fmt_cost(value: object) -> str:
    """Return a US dollar amount with two decimals."""
    number = as_number(value)
    return DASH if number is None else f"${number:,.2f}"


def fmt_bytes(value: object) -> str:
    """Return a byte count in binary units (B, KiB, MiB, GiB, TiB)."""
    size = as_number(value)
    if size is None:
        return DASH
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(size) < 1024:
            return f"{fmt_group(size)} {unit}"
        size /= 1024
    return f"{fmt_group(size)} TiB"


def fmt_share(value: object) -> str:
    """Return a fraction (0.42) as a whole percentage ("42%")."""
    number = as_number(value)
    return DASH if number is None else f"{math.floor(number * 100 + 0.5)}%"


def fmt_ratio(value: object) -> str:
    """Return a multiplier such as retry amplification ("1.25x")."""
    number = as_number(value)
    return DASH if number is None else f"{number:.2f}x"


def fmt_of(value: object, cap: object) -> str:
    """Return "value / cap", with a dash for a missing cap."""
    return f"{fmt_group(value)} / {fmt_group(cap)}"


def short_id(value: object, size: int = 8) -> str:
    """Return the first ``size`` characters of an identifier, as plain text."""
    return flatten(value, limit=200)[:size]


def severity_key(severity_id: object, severity: object) -> str:
    """Return a detection's severity as one of ``SEVERITIES``.

    The store keeps OCSF severities: an id, and a caption such as ``Medium`` or
    ``Informational``. The id decides; without a known id the caption does. A
    severity neither names is returned as its normalized caption.
    """
    if isinstance(severity_id, int) and not isinstance(severity_id, bool):
        if severity_id in SEVERITY_BY_ID:
            return SEVERITY_BY_ID[severity_id]
    key = status_key(severity)
    return SEVERITY_BY_NAME.get(key, key) or UNKNOWN
