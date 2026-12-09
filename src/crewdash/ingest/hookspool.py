"""Hook spool: ``spool/hooks/*.jsonl`` lines become ``hook_events`` rows.

The intake service writes one line per hook post, shaped by
``contracts/hook_spool.schema.json``, with every content field already replaced
by its SHA-256 and byte length. Ingest copies the meta fields and twins, adds
``event_id``, ``source``, ``spool_file``, ``line_no``, ``ts_parsed`` and
``ingested_at``, and enforces the content switch a second time: a content value
found in a spool line is dropped unless ``content.hooks`` is true.
A line that is not a spool object (bad JSON, a missing core key, over the record
limit) is rejected and counted, never guessed at.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Final

from crewdash.config import IngestSettings
from crewdash.ingest.common import (
    SourceCounters,
    as_flag,
    as_str,
    as_uint,
    parse_instant,
)
from crewdash.ingest.ids import SOURCE_HOOK, content_twin
from crewdash.ingest.lineage import LineageResolver, lineage_batch
from crewdash.ingest.schema import (
    HOOK_CONTENT_FIELDS,
    HOOK_FLAG_FIELDS,
    HOOK_LIST_FIELDS,
    HOOK_STRING_FIELDS,
)
from crewdash.ingest.sink import Batch, Row
from crewdash.ingest.streams import SpoolFiles, TailedFile, poll_due
from crewdash.ingest.tail import RawLine, line_object
from crewdash.ingest.watermark import Watermarks

LOG = logging.getLogger(__name__)

KIND: Final[str] = "hooks"
TABLE: Final[str] = "hook_events"
SPOOL_VERSION: Final[int] = 1
MAX_LINES_PER_POLL: Final[int] = 5_000
UINT32_MAX: Final[int] = 2**32 - 1
_SHA256: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")


def parse_spool_line(line: RawLine) -> dict[str, Any] | None:
    """Return the spool object of a line, or None when it is not one."""
    obj = line_object(line)
    if obj is None or obj.get("spool_version") != SPOOL_VERSION:
        return None
    for key in ("ts", "hook_event_name", "session_id"):
        if not isinstance(obj.get(key), str) or not obj[key]:
            return None
    return obj


def _content_columns(
    obj: Mapping[str, Any], name: str, keep_content: bool
) -> tuple[str | None, str, int, bool]:
    """Return (content or None, sha256, bytes, dropped) for one content field."""
    value = obj.get(name)
    sha = as_str(obj.get(f"{name}_sha256"))
    size = as_uint(obj.get(f"{name}_bytes"), UINT32_MAX) or 0
    if value is not None and not _SHA256.fullmatch(sha):
        sha, size = content_twin(value)
    elif sha and not _SHA256.fullmatch(sha):
        sha = ""
    if keep_content and isinstance(value, str):
        return value, sha, size, False
    return None, sha, size, value is not None


def hook_row(
    spool_file: str, line: RawLine, obj: Mapping[str, Any], keep_content: bool
) -> tuple[Row, int]:
    """Return the ``hook_events`` row of a spool line and its dropped-content count."""
    ts = str(obj["ts"])
    row: Row = {
        "event_id": line.event_id,
        "source": SOURCE_HOOK,
        "spool_file": spool_file,
        "line_no": line.line_no,
        "ts": ts,
        "ts_parsed": parse_instant(ts),
        "hook_event_name": str(obj["hook_event_name"]),
        "session_id": str(obj["session_id"]),
    }
    for name in HOOK_STRING_FIELDS:
        row[name] = as_str(obj.get(name))
    row["duration_ms"] = as_uint(obj.get("duration_ms"))
    row["is_interrupt"] = as_flag(obj.get("is_interrupt"))
    row["stop_hook_active"] = as_flag(obj.get("stop_hook_active"))
    dropped = 0
    for name in HOOK_CONTENT_FIELDS:
        value, sha, size, was_dropped = _content_columns(obj, name, keep_content)
        row[name] = value
        row[f"{name}_sha256"] = sha
        row[f"{name}_bytes"] = size
        dropped += int(was_dropped)
    for name in HOOK_FLAG_FIELDS:
        row[name] = as_flag(obj.get(name)) or 0
    for name in HOOK_LIST_FIELDS:
        items = obj.get(name)
        row[name] = (
            [str(item) for item in items if isinstance(item, str)]
            if isinstance(items, list)
            else []
        )
    row["body_bytes"] = as_uint(obj.get("body_bytes"), UINT32_MAX) or 0
    row["ingested_at"] = None
    return row, dropped


class HookSpoolSource:
    """Tail the intake's spool files and feed hook events to the lineage resolver."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        spool_dir: Path,
        settings: IngestSettings,
        watermarks: Watermarks,
        lineage: LineageResolver,
        *,
        keep_content: bool = False,
        max_lines: int = MAX_LINES_PER_POLL,
    ) -> None:
        """Follow ``spool_dir``; ``keep_content`` mirrors ``content.hooks``."""
        self._spool = SpoolFiles(KIND, spool_dir, watermarks)
        self._settings = settings
        self._lineage = lineage
        self._keep_content = keep_content
        self._max_lines = max_lines
        self.counters = SourceCounters()
        self.content_dropped = 0

    @property
    def name(self) -> str:
        """The source's short name (``ingest.hooks`` in heartbeats)."""
        return "hooks"

    def poll(self, has_capacity: Callable[[], bool] = lambda: True) -> list[Batch]:
        """Read new spool lines; return hook rows, then any lineage updates."""
        return poll_due(self._spool.refresh(), has_capacity, self._read, self._failed)

    def _failed(self, tailed: TailedFile, exc: OSError) -> None:
        """Count and log a spool file that cannot be read."""
        self.counters.count_error(exc)
        LOG.error("cannot read hook spool %s: %s", tailed.path, exc)

    def _read(self, name: str, tailed: TailedFile) -> list[Batch]:
        """Read one spool file."""
        result = tailed.read(
            source=SOURCE_HOOK,
            max_line_bytes=self._settings.max_record_bytes,
            max_lines=self._max_lines,
        )
        if result is None:
            self._spool.forget(name)
            return []
        rows: list[Row] = []
        links: list[Row] = []
        dropped = 0
        for line in result.lines:
            obj = parse_spool_line(line)
            if obj is None:
                self.counters.rejected += 1
                self.counters.oversized += int(line.oversized)
                LOG.warning("rejected hook spool line %s:%d", name, line.line_no)
                continue
            row, line_dropped = hook_row(name, line, obj, self._keep_content)
            dropped += line_dropped
            rows.append(row)
            links.extend(self._lineage.observe_hook(row))
        self.counters.rows += len(rows)
        if dropped:
            self.content_dropped += dropped
            LOG.warning(
                "dropped %d content value(s) from %s: content.hooks is off",
                dropped,
                name,
            )
        batches: list[Batch] = []
        if rows or result.lines:
            batches.append(tailed.batch(TABLE, rows))
        if links:
            batches.append(lineage_batch(links))
        return batches
