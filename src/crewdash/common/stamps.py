"""Lenient parsing of stored ISO 8601 stamps, shared by the queries, detect, and ui.

Ledgers may write ``unknown`` (or nothing) where a time belongs; these helpers
turn such values into None instead of raising, and read a stamp without a zone
as UTC.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Final

UNKNOWN: Final[str] = "unknown"
"""The stamp a ledger writes when it does not know the time."""


def stamp_text(value: object) -> str | None:
    """Return a stamp's text without surrounding space, or None.

    A non-string, an empty or blank string, and ``"unknown"`` give None.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text == UNKNOWN:
        return None
    return text


def parse_iso_utc(text: str) -> datetime | None:
    """Return ISO 8601 text as an aware UTC datetime, or None when it does not parse.

    ``datetime.fromisoformat`` does the parsing; a result without a zone is read
    as UTC.
    """
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)
