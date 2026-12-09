"""Run-ledger tailing: every ``events.jsonl`` line becomes one ``ledger_events`` row.

Every line is stored, valid or not; an invalid line carries the reason codes
of ``contracts/event.schema.json`` (DET-03 reads them). ``ts`` is kept exactly
as written; ``'unknown'`` is never replaced or backdated. A line whose parsed
``ts`` is earlier than the previous parsed one in the same ledger is flagged
``ts_out_of_order`` and kept in file order (DET-04). A line over the record
limit is hashed and sized but not parsed.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any, Final

from crewdash.config import IngestSettings
from crewdash.ingest.common import (
    SourceCounters,
    as_str,
    compact_json,
    format_instant,
    parse_instant,
)
from crewdash.ingest.discovery import RunSource
from crewdash.ingest.ids import SOURCE_LEDGER
from crewdash.ingest.schema import validate_ledger_line
from crewdash.ingest.sink import Batch, Row
from crewdash.ingest.streams import TailedFile, poll_due
from crewdash.ingest.tail import RawLine
from crewdash.ingest.watermark import Watermarks

LOG = logging.getLogger(__name__)

KIND: Final[str] = "ledger"
TABLE: Final[str] = "ledger_events"
MAX_LINES_PER_POLL: Final[int] = 5_000


class RunEndTracker:
    """Which runs have shown a ``run_end`` ledger line, and its parsed time."""

    def __init__(self) -> None:
        """Start with no run ended."""
        self._ends: dict[str, datetime | None] = {}

    def mark(self, run_key: str, ts: datetime | None) -> None:
        """Record a ``run_end`` line (the first one wins)."""
        self._ends.setdefault(run_key, ts)

    def ended(self, run_key: str) -> tuple[bool, datetime | None]:
        """Return whether the run ended and the parsed ``ts`` of its run_end line."""
        if run_key in self._ends:
            return True, self._ends[run_key]
        return False, None


def _parse(line: RawLine) -> tuple[dict[str, Any] | None, list[str]]:
    """Parse one ledger line; return the object (or None) and reason codes."""
    if line.data is None:
        return None, ["oversized"]
    try:
        text = line.data.decode("utf-8")
    except UnicodeDecodeError:
        return None, ["not_utf8"]
    try:
        obj = json.loads(text)
    except ValueError:
        return None, ["not_json"]
    if not isinstance(obj, dict):
        return None, ["not_object"]
    return obj, validate_ledger_line(obj)


def ledger_row(
    run: RunSource, line: RawLine, previous: datetime | None
) -> tuple[Row, datetime | None]:
    """Return the ``ledger_events`` row of one line and the new previous ``ts``."""
    obj, reasons = _parse(line)
    data: dict[str, Any] = obj or {}
    ts = as_str(data.get("ts"))
    ts_parsed = parse_instant(ts)
    detail = data.get("detail")
    out_of_order = bool(ts_parsed and previous and ts_parsed < previous)
    row: Row = {
        "event_id": line.event_id,
        "source": SOURCE_LEDGER,
        "project": run.project,
        "workflow": run.workflow,
        "run_id": run.run_id,
        "run_key": run.run_key,
        "source_path": run.ledger_rel,
        "line_no": line.line_no,
        "byte_offset": line.offset,
        "line_sha256": line.sha256,
        "line_bytes": line.size,
        "ts": ts,
        "ts_parsed": ts_parsed,
        "level": as_str(data.get("level")),
        "step": as_str(data.get("step")),
        "event": as_str(data.get("event")),
        "message": as_str(data.get("message")),
        "detail": "" if detail is None else compact_json(detail),
        "detail_present": int(isinstance(detail, dict)),
        "node": as_str(detail.get("node")) if isinstance(detail, dict) else "",
        "valid": int(obj is not None and not reasons),
        "invalid_reasons": reasons,
        "ts_out_of_order": int(out_of_order),
        "ingested_at": None,
    }
    return row, (ts_parsed if ts_parsed is not None else previous)


class LedgerSource:
    """Tail every discovered ``events.jsonl`` from its watermark."""

    def __init__(
        self,
        settings: IngestSettings,
        watermarks: Watermarks,
        tracker: RunEndTracker,
        *,
        max_lines: int = MAX_LINES_PER_POLL,
    ) -> None:
        """Follow ledgers with the given limits."""
        self._settings = settings
        self._watermarks = watermarks
        self._tracker = tracker
        self._max_lines = max_lines
        self._files: dict[str, tuple[RunSource, TailedFile]] = {}
        self.counters = SourceCounters()

    @property
    def name(self) -> str:
        """The source's short name (``ingest.ledger`` in heartbeats)."""
        return "ledger"

    def track(self, run: RunSource) -> None:
        """Start following a run's ledger (once)."""
        if run.ledger_path is None or run.ledger_rel in self._files:
            return
        tailed = TailedFile(KIND, run.ledger_rel, run.ledger_path, self._watermarks)
        if tailed.extra.get("run_end_seen"):
            self._tracker.mark(
                run.run_key, parse_instant(tailed.extra.get("run_end_ts", ""))
            )
        self._files[run.ledger_rel] = (run, tailed)

    @property
    def tracked(self) -> int:
        """Number of ledgers followed."""
        return len(self._files)

    def poll(self, has_capacity: Callable[[], bool] = lambda: True) -> list[Batch]:
        """Read new lines from every changed ledger and return their batches."""
        return poll_due(
            list(self._files.values()), has_capacity, self._read, self._failed
        )

    def _failed(self, tailed: TailedFile, exc: OSError) -> None:
        """Count and log a ledger that cannot be read."""
        self.counters.count_error(exc)
        LOG.error("cannot read ledger %s: %s", tailed.path, exc)

    def _read(self, run: RunSource, tailed: TailedFile) -> list[Batch]:
        """Read one ledger and return its batch (none when nothing is new)."""
        result = tailed.read(
            source=SOURCE_LEDGER,
            max_line_bytes=self._settings.max_record_bytes,
            max_lines=self._max_lines,
        )
        if result is None:
            self._files.pop(run.ledger_rel, None)
            return []
        if result.reset:
            tailed.extra.pop("prev_ts", None)
        if not result.lines:
            return []
        previous = parse_instant(tailed.extra.get("prev_ts", ""))
        rows: list[Row] = []
        for line in result.lines:
            row, previous = ledger_row(run, line, previous)
            rows.append(row)
            self.counters.rows += 1
            self.counters.invalid += 0 if row["valid"] else 1
            self.counters.oversized += int(line.oversized)
            if row["event"] == "run_end" and not tailed.extra.get("run_end_seen"):
                tailed.extra["run_end_seen"] = True
                ended = row["ts_parsed"]
                tailed.extra["run_end_ts"] = format_instant(ended) if ended else ""
                self._tracker.mark(run.run_key, ended)
        if previous is not None:
            tailed.extra["prev_ts"] = format_instant(previous)
        return [tailed.batch(TABLE, rows)]
