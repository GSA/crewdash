"""Time helpers shared by the query module, the graph builder, and the API.

Every stored time is UTC. Stamps written by ledgers stay as written (``unknown``
included); these helpers parse them when a figure needs arithmetic and format
datetimes as ISO 8601 with a ``Z`` suffix.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Final

from crewdash.common.stamps import parse_iso_utc, stamp_text

UTC: Final = timezone.utc
EPOCH: Final[datetime] = datetime(1970, 1, 1, tzinfo=UTC)
ISO_Z: Final[re.Pattern[str]] = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$"
)
_DATE_ONLY: Final[re.Pattern[str]] = re.compile(r"^\d{4}-\d{2}-\d{2}$")
UNKNOWN: Final[str] = "unknown"


def utcnow() -> datetime:
    """Return the current time as an aware UTC datetime."""
    return datetime.now(tz=UTC)


def to_utc(value: datetime) -> datetime:
    """Return ``value`` as an aware UTC datetime (naive values are taken as UTC)."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def iso(value: datetime | None) -> str | None:
    """Format a datetime as ``YYYY-MM-DDTHH:MM:SS.mmmZ``; None stays None."""
    if value is None:
        return None
    moment = to_utc(value)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def iso_required(value: datetime) -> str:
    """Format a datetime that is known to be present."""
    moment = to_utc(value)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def parse_stamp(value: object) -> datetime | None:
    """Parse a stored stamp leniently; ``unknown``, empty, or junk gives None."""
    if isinstance(value, datetime):
        return to_utc(value)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    text = stamp_text(value)
    if text is None:
        return None
    if _DATE_ONLY.match(text):
        return datetime.fromisoformat(text).replace(tzinfo=UTC)
    return parse_iso_utc(text.replace("Z", "+00:00"))


def parse_query_time(value: str) -> datetime:
    """Parse an API ``date-time`` parameter strictly; raise ValueError when invalid."""
    text = value.strip()
    if not text or len(text) > 40:
        raise ValueError("invalid date-time")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("invalid date-time") from exc
    return to_utc(parsed)


def seconds_between(start: datetime | None, end: datetime | None) -> float | None:
    """Return ``end - start`` in seconds, or None when either is missing or negative."""
    if start is None or end is None:
        return None
    delta = (to_utc(end) - to_utc(start)).total_seconds()
    return delta if delta >= 0 else None


def graph_stamp(value: object) -> str | None:
    """Return a stamp accepted by graph.schema.json (ISO Z, ``unknown``, or None)."""
    if value is None:
        return None
    if isinstance(value, str):
        if value == UNKNOWN or ISO_Z.match(value):
            return value
        if not value.strip():
            return None
    parsed = parse_stamp(value)
    return iso(parsed) if parsed is not None else None


def epoch_ms(value: datetime) -> int:
    """Return milliseconds since the Unix epoch."""
    return int((to_utc(value) - EPOCH) / timedelta(milliseconds=1))


def from_epoch_ms(value: int) -> datetime:
    """Return the UTC datetime of an epoch-millisecond count."""
    return EPOCH + timedelta(milliseconds=value)
