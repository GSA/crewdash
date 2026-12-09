"""Per-file read cursor and committed watermark for the JSONL sources.

The read cursor moves as soon as lines are handed to the writer; the watermark
moves only when the writer reports those lines stored. After a restart the
cursor starts at the watermark, so lines that were read but never stored are
read again.

``SpoolFiles`` follows every file of a spool folder, and ``poll_due`` is the
polling loop the JSONL sources share: it reads each changed file while the
writer has room and reports a file that cannot be read to its source.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, TypeVar

from crewdash.ingest.discovery import discover_spool
from crewdash.ingest.sink import Batch, Row, rows_token
from crewdash.ingest.tail import TailPosition, TailResult, read_new_lines
from crewdash.ingest.watermark import Watermarks

LOG = logging.getLogger(__name__)

POLL_ROW_BUDGET = 20_000
"""Rows one poll of one source may gather before it stops (design default).

The writer's capacity only changes when a poll's batches are submitted, so
without this budget one poll over thousands of files could read them all."""

_POSITION_KEYS = frozenset(TailPosition().to_state())

Key = TypeVar("Key")


class TailedFile:  # pylint: disable=too-many-instance-attributes
    """One JSONL file followed from its watermark."""

    def __init__(
        self, kind: str, stream: str, path: Path, watermarks: Watermarks
    ) -> None:
        """Load the committed watermark of ``stream`` as the read cursor."""
        self.kind = kind
        self.stream = stream
        self.path = path
        self._watermarks = watermarks
        state = watermarks.load(kind, stream)
        self.position = TailPosition.from_state(state)
        self.extra: dict[str, Any] = {
            key: value for key, value in state.items() if key not in _POSITION_KEYS
        }
        self._last_stat: tuple[int, int, int, int] | None = None
        self._more = True

    def due(self) -> bool:
        """Return True when the file changed since the last read (or may hold more)."""
        try:
            info = os.stat(self.path, follow_symlinks=False)
        except FileNotFoundError:
            return False
        signature = (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)
        if self._more or signature != self._last_stat:
            self._last_stat = signature
            return True
        return False

    def read(
        self, *, source: str, max_line_bytes: int, max_lines: int
    ) -> TailResult | None:
        """Read new complete lines; None when the file vanished."""
        try:
            result = read_new_lines(
                self.path,
                self.position,
                source=source,
                stream=self.stream,
                max_line_bytes=max_line_bytes,
                max_lines=max_lines,
            )
        except FileNotFoundError:
            LOG.info("source %s disappeared", self.path)
            return None
        if result.reset:
            LOG.warning("source %s was truncated or replaced; re-reading", self.path)
        self._more = len(result.lines) >= max_lines
        self.position = result.position
        return result

    def commit_callback(self) -> Callable[[], None]:
        """Return a callback that saves the current cursor as the watermark."""
        state = {**self.extra, **self.position.to_state()}
        watermarks, kind, stream = self._watermarks, self.kind, self.stream

        def commit() -> None:
            watermarks.save(kind, stream, state)

        return commit

    def batch(self, table: str, rows: list[Row]) -> Batch:
        """Return the batch of rows read so far; storing it saves the cursor."""
        return Batch(
            table=table,
            rows=rows,
            token=rows_token(table, rows),
            on_commit=self.commit_callback(),
        )


class SpoolFiles:
    """The files of one spool folder, each followed from its watermark."""

    def __init__(self, kind: str, spool_dir: Path, watermarks: Watermarks) -> None:
        """Follow the files directly inside ``spool_dir`` under watermark ``kind``."""
        self.kind = kind
        self.spool_dir = spool_dir
        self._watermarks = watermarks
        self._files: dict[str, TailedFile] = {}

    def refresh(self) -> list[tuple[str, TailedFile]]:
        """Follow the files that appeared since the last call; return every file."""
        for path in discover_spool(self.spool_dir):
            if path.name not in self._files:
                self._files[path.name] = TailedFile(
                    self.kind, path.name, path, self._watermarks
                )
        return list(self._files.items())

    def forget(self, name: str) -> None:
        """Stop following a file that vanished (a later refresh finds it again)."""
        self._files.pop(name, None)


def poll_due(
    files: Iterable[tuple[Key, TailedFile]],
    has_capacity: Callable[[], bool],
    read: Callable[[Key, TailedFile], list[Batch]],
    failed: Callable[[TailedFile, OSError], None],
    budget: int = POLL_ROW_BUDGET,
) -> list[Batch]:
    """Read every changed file in order while the writer has room.

    Stops at the first file met without capacity or once ``budget`` rows were
    gathered by this call, skips files that did not change, and hands a file
    whose read raised ``OSError`` to ``failed``. Returns the batches read.
    """
    batches: list[Batch] = []
    gathered = 0
    for key, tailed in files:
        if gathered >= budget or not has_capacity():
            break
        if not tailed.due():
            continue
        try:
            read_batches = read(key, tailed)
        except OSError as exc:
            failed(tailed, exc)
            continue
        batches.extend(read_batches)
        gathered += sum(len(batch.rows) for batch in read_batches)
    return batches
