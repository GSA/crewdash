"""Value helpers for the derived tables (``crewdash.ingest.derived``).

They coerce stored ClickHouse values (naive or aware datetimes, integers, text,
JSON objects) to the forms the ``sessions`` and ``runs_index`` derivation
compares and sums. ``crewdash.ingest.derived`` imports every helper it uses
from here.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final

EPOCH: Final[datetime] = datetime(1970, 1, 1, tzinfo=UTC)


def as_utc(value: object) -> datetime | None:
    """Return a datetime in UTC truncated to milliseconds (naive means UTC)."""
    if not isinstance(value, datetime):
        return None
    moment = value.replace(tzinfo=UTC) if value.tzinfo is None else value
    moment = moment.astimezone(UTC)
    return moment.replace(microsecond=(moment.microsecond // 1000) * 1000)


def _param_time(value: datetime) -> str:
    """Return a UTC instant as a ClickHouse DateTime64 parameter string."""
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def _int(value: object) -> int:
    """Return a non-negative integer value (0 for anything else)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(value, 0)


def _text(value: object) -> str:
    """Return a string value, '' for anything else."""
    return value if isinstance(value, str) else ""


def _dict(value: object) -> dict[str, Any]:
    """Return ``value`` when it is an object, otherwise an empty dict."""
    return value if isinstance(value, dict) else {}


def _dedupe(rows: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Return rows unique by ``event_id`` (unmerged duplicates collapse)."""
    seen: dict[str, Mapping[str, Any]] = {}
    for row in rows:
        seen.setdefault(str(row["event_id"]), row)
    return list(seen.values())


def _when(row: Mapping[str, Any], key: str = "ts_parsed") -> datetime:
    """Return a row's parsed time for sorting (the epoch when unknown)."""
    return as_utc(row.get(key)) or EPOCH


def _latest(rows: Sequence[Mapping[str, Any]], key: str) -> str:
    """Return the newest non-empty value of ``key`` (rows sorted by time)."""
    values = [_text(row.get(key)) for row in rows if _text(row.get(key))]
    return values[-1] if values else ""
