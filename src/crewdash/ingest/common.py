"""Small helpers shared by the ingest sources: clocks, stamps, and JSON text."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

_INSTANT: Final[re.Pattern[str]] = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})"
    r"(?:\.([0-9]+))?Z"
)


def utc_now() -> datetime:
    """Return the current UTC time, truncated to milliseconds."""
    now = datetime.now(UTC)
    return now.replace(microsecond=(now.microsecond // 1000) * 1000)


def parse_instant(value: object) -> datetime | None:
    """Parse an ISO 8601 UTC instant (``...THH:MM:SS[.fff]Z``) to milliseconds.

    Returns None for ``'unknown'``, a date-only stamp (not a point in time), any
    other format, or an impossible date; the raw text is kept elsewhere as given.
    """
    if not isinstance(value, str):
        return None
    match = _INSTANT.fullmatch(value)
    if match is None:
        return None
    year, month, day, hour, minute, second, fraction = match.groups()
    millis = int((fraction or "0")[:3].ljust(3, "0"))
    try:
        return datetime(
            int(year),
            int(month),
            int(day),
            int(hour),
            int(minute),
            int(second),
            millis * 1000,
            tzinfo=UTC,
        )
    except ValueError:
        return None


def format_instant(value: datetime) -> str:
    """Return a UTC instant as ``YYYY-MM-DDTHH:MM:SS.fffZ``."""
    utc = value.astimezone(UTC)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def compact_json(value: object) -> str:
    """Return compact JSON text, keeping key order and non-ASCII characters."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def as_str(value: object) -> str:
    """Return ``value`` when it is a string, otherwise ``''``."""
    return value if isinstance(value, str) else ""


def as_uint(value: object, maximum: int = 2**64 - 1) -> int | None:
    """Return a non-negative integer within ``maximum`` (never a bool), else None."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0 or value > maximum:
        return None
    return value


def as_flag(value: object) -> int | None:
    """Return 0 or 1 for a boolean or a 0/1 integer, otherwise None."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int) and value in (0, 1):
        return value
    return None


@dataclass
class SourceCounters:
    """Counts a source reports in its heartbeat, reset each time they are taken."""

    rows: int = 0
    invalid: int = 0
    oversized: int = 0
    errors: int = 0
    rejected: int = 0
    last_error: str = ""

    def count_error(self, exc: BaseException) -> None:
        """Count one failed read or poll and remember the exception's type name."""
        self.errors += 1
        self.last_error = type(exc).__name__

    def take(self) -> dict[str, Any]:
        """Return the counts and reset them."""
        snapshot: dict[str, Any] = {
            "rows": self.rows,
            "invalid": self.invalid,
            "oversized": self.oversized,
            "errors": self.errors,
            "rejected": self.rejected,
            "last_error": self.last_error,
        }
        self.rows = self.invalid = self.oversized = self.errors = self.rejected = 0
        self.last_error = ""
        return snapshot
