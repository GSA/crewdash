"""Read complete JSONL lines after a byte-offset watermark.

* A last line without its newline is held back: the returned offset stays at
  its first byte, so the next poll reads it whole once the writer finishes it.
* A line longer than the record limit is hashed and sized in chunks, never held
  in memory and never parsed (``oversized``).
* Files are opened with ``O_NOFOLLOW`` where the platform has it, so a symlink
  swapped in for a source file is refused rather than followed.
* A file that shrank below the watermark, or whose first bytes changed, was
  truncated or replaced: it is read again from the start, and the deterministic
  ``event_id`` collapses the lines already stored.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from crewdash.ingest.ids import derive_event_id, event_id_head

CHUNK_BYTES: Final[int] = 65536
HEAD_BYTES: Final[int] = 1024


class SourceFileError(OSError):
    """Raised when a source path is not a regular file (for example a symlink)."""


@dataclass(frozen=True)
class RawLine:
    """One complete line of a JSONL source."""

    line_no: int
    offset: int
    size: int
    data: bytes | None
    sha256: str
    event_id: str

    @property
    def oversized(self) -> bool:
        """True when the line exceeded the record limit and was not kept."""
        return self.data is None


def line_object(line: RawLine) -> dict[str, Any] | None:
    """Return a line's JSON object, or None (oversized, not UTF-8 JSON, no object)."""
    if line.data is None:
        return None
    try:
        obj = json.loads(line.data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


@dataclass
class TailPosition:
    """Where the next read of one file starts."""

    offset: int = 0
    line_no: int = 0
    head_len: int = 0
    head_sha256: str = ""

    def to_state(self) -> dict[str, Any]:
        """Return the JSON-ready form saved in a watermark."""
        return {
            "offset": self.offset,
            "line_no": self.line_no,
            "head_len": self.head_len,
            "head_sha256": self.head_sha256,
        }

    @classmethod
    def from_state(cls, state: dict[str, Any]) -> TailPosition:
        """Rebuild a position from a watermark (missing keys mean the start)."""

        def _int(key: str) -> int:
            value = state.get(key, 0)
            return value if isinstance(value, int) and value >= 0 else 0

        head = state.get("head_sha256", "")
        return cls(
            offset=_int("offset"),
            line_no=_int("line_no"),
            head_len=_int("head_len"),
            head_sha256=head if isinstance(head, str) else "",
        )


@dataclass(frozen=True)
class TailResult:
    """Lines read by one call and the position after the last complete one."""

    lines: list[RawLine]
    position: TailPosition
    reset: bool
    pending_bytes: int


def open_nofollow(path: Path) -> int:
    """Open a regular file read-only without following a final symlink."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    if path.is_symlink():
        raise SourceFileError(f"refusing symlink: {path}")
    descriptor = os.open(path, flags)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise SourceFileError(f"not a regular file: {path}")
    return descriptor


def read_file_bytes(path: Path, limit: int) -> bytes | None:
    """Return a whole regular file, or None when it is larger than ``limit``."""
    descriptor = open_nofollow(path)
    with os.fdopen(descriptor, "rb") as handle:
        data = handle.read(limit + 1)
    return None if len(data) > limit else data


class _LineBuilder:  # pylint: disable=too-many-instance-attributes
    """Accumulate one line's bytes, switching to hashing once it is too long."""

    def __init__(
        self, source: str, stream: str, line_no: int, offset: int, limit: int
    ) -> None:
        """Start a line at ``offset`` with 1-based number ``line_no``."""
        self.source = source
        self.stream = stream
        self.line_no = line_no
        self.offset = offset
        self.limit = limit
        self.size = 0
        self.buffer = bytearray()
        self.line_hash: Any = None
        self.id_hash: Any = None

    def add(self, chunk: bytes) -> None:
        """Append bytes of the current line."""
        if not chunk:
            return
        self.size += len(chunk)
        if self.line_hash is None and self.size <= self.limit:
            self.buffer.extend(chunk)
            return
        if self.line_hash is None:
            self.line_hash = hashlib.sha256(self.buffer)
            self.id_hash = hashlib.sha256(
                event_id_head(self.source, self.stream, self.line_no)
            )
            self.id_hash.update(self.buffer)
            self.buffer = bytearray()
        self.line_hash.update(chunk)
        self.id_hash.update(chunk)

    def successor(self) -> _LineBuilder:
        """Return the next line's builder; it starts after this line's newline."""
        return _LineBuilder(
            self.source,
            self.stream,
            self.line_no + 1,
            self.offset + self.size + 1,
            self.limit,
        )

    def finish(self) -> RawLine:
        """Return the completed line."""
        if self.line_hash is None:
            data = bytes(self.buffer)
            return RawLine(
                line_no=self.line_no,
                offset=self.offset,
                size=self.size,
                data=data,
                sha256=hashlib.sha256(data).hexdigest(),
                event_id=derive_event_id(self.source, self.stream, self.line_no, data),
            )
        return RawLine(
            line_no=self.line_no,
            offset=self.offset,
            size=self.size,
            data=None,
            sha256=self.line_hash.hexdigest(),
            event_id=self.id_hash.hexdigest(),
        )


def _head_digest(handle: Any, length: int) -> str:
    """Return the SHA-256 of the first ``length`` bytes of an open file."""
    handle.seek(0)
    return hashlib.sha256(handle.read(length)).hexdigest()


def _resume(handle: Any, position: TailPosition) -> tuple[TailPosition, bool]:
    """Return where reading starts and whether the file was truncated or replaced.

    A file that shrank below the watermark, or whose first bytes changed, is read
    again from the start.
    """
    size = os.fstat(handle.fileno()).st_size
    start = TailPosition(**vars(position))
    if start.offset > size or (
        start.head_len
        and (
            size < start.head_len
            or _head_digest(handle, start.head_len) != start.head_sha256
        )
    ):
        return TailPosition(), True
    return start, False


def _split_chunk(
    chunk: bytes, builder: _LineBuilder, lines: list[RawLine], max_lines: int
) -> _LineBuilder:
    """Feed one chunk to ``builder``, appending each completed line to ``lines``.

    Returns the builder of the line still open. Bytes after the line that
    reaches ``max_lines`` are left unread; the next call reads them again.
    """
    view = memoryview(chunk)
    cursor = 0
    while cursor < len(chunk) and len(lines) < max_lines:
        newline = chunk.find(b"\n", cursor)
        if newline < 0:
            builder.add(bytes(view[cursor:]))
            break
        builder.add(bytes(view[cursor:newline]))
        lines.append(builder.finish())
        builder = builder.successor()
        cursor = newline + 1
    return builder


def _read_lines(
    handle: Any, builder: _LineBuilder, max_lines: int
) -> tuple[list[RawLine], _LineBuilder]:
    """Read up to ``max_lines`` complete lines from the handle's position.

    Returns them and the builder of the incomplete line that follows them, whose
    ``offset`` is the end of the last complete line.
    """
    lines: list[RawLine] = []
    while len(lines) < max_lines:
        chunk = handle.read(CHUNK_BYTES)
        if not chunk:
            break
        builder = _split_chunk(chunk, builder, lines, max_lines)
    return lines, builder


def _end_position(
    handle: Any, start: TailPosition, offset: int, count: int
) -> TailPosition:
    """Return the position after ``count`` lines read from ``start`` to ``offset``."""
    head_len = min(HEAD_BYTES, offset)
    head_sha = start.head_sha256 if head_len == start.head_len else ""
    if head_len and head_len != start.head_len:
        head_sha = _head_digest(handle, head_len)
    return TailPosition(
        offset=offset,
        line_no=start.line_no + count,
        head_len=head_len,
        head_sha256=head_sha,
    )


def read_new_lines(  # pylint: disable=too-many-arguments
    path: Path,
    position: TailPosition,
    *,
    source: str,
    stream: str,
    max_line_bytes: int,
    max_lines: int,
) -> TailResult:
    """Read up to ``max_lines`` complete lines after ``position``."""
    descriptor = open_nofollow(path)
    with os.fdopen(descriptor, "rb") as handle:
        start, reset = _resume(handle, position)
        handle.seek(start.offset)
        first = _LineBuilder(
            source, stream, start.line_no + 1, start.offset, max_line_bytes
        )
        lines, builder = _read_lines(handle, first, max_lines)
        end = _end_position(handle, start, builder.offset, len(lines))
    return TailResult(
        lines=lines, position=end, reset=reset, pending_bytes=builder.size
    )
