"""The sealer: spool lines into daily hash-chained, signed NDJSON segments.

Every cycle the sealer reads the complete new lines of each spool file
(``spool/hooks/*.jsonl`` from intake, ``spool/otlp/*.jsonl`` from the
collector's file exporter), appends one chained record per line to the
current UTC day's segment, and rewrites that day's checkpoint and signature.
When the UTC date changes it closes the previous day: a final checkpoint
marked ``closed`` and the segment compressed to ``.ndjson.zst``.

Spool files are tracked by device and inode, with a hash of their first
bytes, so a file the collector rotates (renamed) is not sealed twice and a new
file under an old name starts from its first byte. A partial last line waits
for its newline. The byte offsets live in ``audit/.sealer_state.json``; on
start the sealer also reads the newest segment, so records appended just
before a crash are never sealed again.

The spool holds only redacted lines (intake hashes hook content in memory;
the collector deletes OTel content), so the archive holds no ``content``.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Final

import zstandard
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from crewdash.audit.chain import (
    FORMAT_VERSION,
    GENESIS,
    PRIVATE_KEY_FILE,
    AuditError,
    canonical,
    day_paths,
    key_id,
    load_private_key,
    record_hash,
    sealed_days,
    segment_values,
    sha256_hex,
    sign,
    write_atomic,
)

LOG = logging.getLogger(__name__)

SPOOL_SOURCES: Final[tuple[str, ...]] = ("hooks", "otlp")
STATE_FILE: Final[str] = ".sealer_state.json"
HEAD_BYTES: Final[int] = 256
CYCLE_BUDGET_BYTES: Final[int] = 32 << 20


def iso_ms(moment: datetime) -> str:
    """Return a UTC timestamp with milliseconds and a ``Z`` suffix."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + (
        f"{moment.microsecond // 1000:03d}Z"
    )


@dataclass
class FileMark:
    """How far one spool file has been sealed.

    ``head`` is the SHA-256 of the file's first ``head_len`` bytes, which tells
    a grown file from a new file that reuses an inode.
    """

    name: str
    offset: int
    head: str
    head_len: int = 0


@dataclass
class SealState:
    """The sealer's position: spool offsets and the end of the chain."""

    marks: dict[str, FileMark] = field(default_factory=dict)
    seq: int = 0
    last_hash: str = GENESIS
    day: str = ""
    last_checkpoint_sha256: str = ""


@dataclass(frozen=True)
class SealResult:
    """What one cycle sealed."""

    day: date
    records: int
    last_seq: int
    closed_days: tuple[date, ...] = ()


def read_segment_bytes(paths_segment: Path, paths_compressed: Path) -> bytes:
    """Return a segment's uncompressed bytes (plain file preferred)."""
    if paths_segment.is_file():
        return paths_segment.read_bytes()
    if paths_compressed.is_file():
        with paths_compressed.open("rb") as handle:
            reader = zstandard.ZstdDecompressor().stream_reader(handle)
            return reader.read()
    return b""


def parse_records(data: bytes) -> Iterator[dict[str, Any]]:
    """Yield the records of a segment's bytes, skipping a torn last line."""
    for _number, value in segment_values(data):
        if isinstance(value, dict):
            yield value


class Sealer:
    """Seal one data home's spool into its audit archive."""

    def __init__(
        self,
        data_home: Path,
        *,
        key_loader: Callable[[Path], Ed25519PrivateKey] = load_private_key,
    ) -> None:
        """Bind the sealer to ``data_home``; the key is loaded on first use."""
        self.spool_dir = data_home / "spool"
        self.audit_dir = data_home / "audit"
        self.key_path = data_home / "keys" / PRIVATE_KEY_FILE
        self._key_loader = key_loader
        self._key: Ed25519PrivateKey | None = None
        self.state = self._recover()

    # ---------------------------------------------------------------- state

    def _state_path(self) -> Path:
        """Return the state file's path."""
        return self.audit_dir / STATE_FILE

    def _load_state(self) -> SealState:
        """Read the state file, or start empty."""
        path = self._state_path()
        if not path.is_file():
            return SealState()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            marks = {
                key: FileMark(**value) for key, value in raw.get("marks", {}).items()
            }
            return SealState(
                marks=marks,
                seq=int(raw["seq"]),
                last_hash=str(raw["last_hash"]),
                day=str(raw.get("day", "")),
                last_checkpoint_sha256=str(raw.get("last_checkpoint_sha256", "")),
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise AuditError(f"cannot read the sealer state {path}: {exc}") from exc

    def _save_state(self) -> None:
        """Write the state file atomically."""
        payload = asdict(self.state)
        write_atomic(self._state_path(), canonical(payload) + b"\n")

    def _recover(self) -> SealState:
        """Load the state and advance it past records already in the archive."""
        state = self._load_state()
        days = sealed_days(self.audit_dir)
        scan = days if not self._state_path().is_file() else days[-1:]
        for day in scan:
            paths = day_paths(self.audit_dir, day)
            data = read_segment_bytes(paths.segment, paths.compressed)
            for record in parse_records(data):
                seq = int(record.get("seq", 0))
                if seq > state.seq:
                    state.seq = seq
                    state.last_hash = str(record.get("hash", state.last_hash))
                    state.day = day.isoformat()
                file_key = str(record.get("file_key", ""))
                end = int(record.get("end", 0))
                mark = state.marks.get(file_key)
                if mark is None:
                    state.marks[file_key] = FileMark(
                        name=str(record.get("file", "")), offset=end, head=""
                    )
                elif end > mark.offset:
                    mark.offset = end
            checkpoint = paths.checkpoint
            if checkpoint.is_file():
                state.last_checkpoint_sha256 = sha256_hex(checkpoint.read_bytes())
        return state

    # ------------------------------------------------------------------ key

    def _signing_key(self) -> Ed25519PrivateKey:
        """Return the signing key, loading it on first use."""
        if self._key is None:
            self._key = self._key_loader(self.key_path)
        return self._key

    # -------------------------------------------------------------- reading

    def _spool_files(self) -> list[tuple[str, Path]]:
        """Return ``(source, path)`` for every spool file, in a stable order."""
        found: list[tuple[str, Path]] = []
        for source in SPOOL_SOURCES:
            folder = self.spool_dir / source
            if folder.is_dir():
                found.extend((source, path) for path in sorted(folder.glob("*.jsonl")))
        return found

    def _new_lines(
        self, source: str, path: Path, budget: int
    ) -> tuple[str, list[tuple[int, bytes]], int]:
        """Return the file key, the complete new lines with offsets, and the end."""
        stat = path.stat()
        file_key = f"{stat.st_dev}:{stat.st_ino}"
        with path.open("rb") as handle:
            prefix = handle.read(HEAD_BYTES)
            mark = self.state.marks.get(file_key)
            offset = 0
            if mark is not None and (
                not mark.head or sha256_hex(prefix[: mark.head_len]) == mark.head
            ):
                offset = mark.offset
            if offset > stat.st_size:
                LOG.warning("spool file %s shrank; sealing it anew", path.name)
                offset = 0
            handle.seek(offset)
            data = handle.read(max(min(stat.st_size - offset, budget), 0))
        self.state.marks[file_key] = FileMark(
            name=f"{source}/{path.name}",
            offset=offset,
            head=sha256_hex(prefix),
            head_len=len(prefix),
        )
        cut = data.rfind(b"\n")
        if cut < 0:
            return file_key, [], offset
        lines: list[tuple[int, bytes]] = []
        position = offset
        for line in data[: cut + 1].split(b"\n")[:-1]:
            lines.append((position, line))
            position += len(line) + 1
        return file_key, lines, position

    def _record(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self, source: str, name: str, file_key: str, offset: int, line: bytes, now: str
    ) -> dict[str, Any]:
        """Return the next chained record for one spool line."""
        record: dict[str, Any] = {
            "seq": self.state.seq + 1,
            "sealed_at": now,
            "source": source,
            "file": name,
            "file_key": file_key,
            "offset": offset,
            "end": offset + len(line) + 1,
            "line_sha256": sha256_hex(line),
            "prev": self.state.last_hash,
        }
        try:
            record["line"] = line.decode("utf-8")
        except UnicodeDecodeError:
            record["line_b64"] = base64.b64encode(line).decode("ascii")
        record["hash"] = record_hash(record)
        self.state.seq = record["seq"]
        self.state.last_hash = record["hash"]
        return record

    # ---------------------------------------------------------- checkpoints

    def _write_checkpoint(self, day: date, *, closed: bool, file_name: str) -> None:
        """Write and sign ``day``'s checkpoint over its whole segment."""
        paths = day_paths(self.audit_dir, day)
        data = read_segment_bytes(paths.segment, paths.compressed)
        records = list(parse_records(data))
        checkpoint = {
            "version": FORMAT_VERSION,
            "date": day.isoformat(),
            "file": file_name,
            "records": len(records),
            "first_seq": int(records[0]["seq"]) if records else 0,
            "last_seq": int(records[-1]["seq"]) if records else 0,
            "first_prev": str(records[0]["prev"]) if records else "",
            "last_hash": str(records[-1]["hash"]) if records else "",
            "segment_bytes": len(data),
            "segment_sha256": sha256_hex(data),
            "closed": closed,
            "sealed_at": iso_ms(datetime.now(UTC)),
            "key_id": key_id(self._signing_key().public_key()),
            "prev_checkpoint_sha256": self._previous_checkpoint_sha256(day),
        }
        body = canonical(checkpoint) + b"\n"
        write_atomic(paths.signature, sign(self._signing_key(), body))
        write_atomic(paths.checkpoint, body)
        self.state.last_checkpoint_sha256 = sha256_hex(body)

    def _stored_checkpoint(self, day: date) -> dict[str, Any]:
        """Return ``day``'s checkpoint as stored, or an empty mapping."""
        path = day_paths(self.audit_dir, day).checkpoint
        if not path.is_file():
            return {}
        try:
            value = json.loads(path.read_bytes())
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    def _previous_checkpoint_sha256(self, day: date) -> str:
        """Return the SHA-256 of the last sealed day's checkpoint before ``day``."""
        earlier = [item for item in sealed_days(self.audit_dir) if item < day]
        if not earlier:
            return ""
        path = day_paths(self.audit_dir, earlier[-1]).checkpoint
        return sha256_hex(path.read_bytes()) if path.is_file() else ""

    def close_day(self, day: date) -> None:
        """Compress ``day``'s segment and write its final, closed checkpoint."""
        paths = day_paths(self.audit_dir, day)
        stored = self._stored_checkpoint(day)
        if stored.get("closed") is True and not paths.segment.is_file():
            return
        if paths.segment.is_file():
            data = paths.segment.read_bytes()
            packed = zstandard.ZstdCompressor(level=9).compress(data)
            write_atomic(paths.compressed, packed)
        if paths.compressed.is_file() or paths.segment.is_file():
            self._write_checkpoint(day, closed=True, file_name=paths.compressed.name)
        if paths.segment.is_file() and paths.compressed.is_file():
            paths.segment.unlink()
        LOG.info("closed audit segment %s", day.isoformat())

    # ---------------------------------------------------------------- cycle

    def seal_once(  # pylint: disable=too-many-locals
        self, now: datetime | None = None
    ) -> SealResult:
        """Seal every complete new spool line into today's segment."""
        moment = now or datetime.now(UTC)
        today = moment.astimezone(UTC).date()
        closed: list[date] = []
        if self.state.day and self.state.day != today.isoformat():
            previous = date.fromisoformat(self.state.day)
            self.close_day(previous)
            closed.append(previous)
        stamp = iso_ms(moment)
        budget = CYCLE_BUDGET_BYTES
        records: list[dict[str, Any]] = []
        ends: dict[str, int] = {}
        for source, path in self._spool_files():
            if budget <= 0:
                break
            file_key, lines, end = self._new_lines(source, path, budget)
            name = self.state.marks[file_key].name
            for offset, line in lines:
                budget -= len(line) + 1
                if line.strip():
                    record = self._record(source, name, file_key, offset, line, stamp)
                    records.append(record)
            ends[file_key] = end
        paths = day_paths(self.audit_dir, today)
        if records:
            paths.segment.parent.mkdir(parents=True, exist_ok=True)
            with paths.segment.open("ab") as handle:
                for record in records:
                    handle.write(canonical(record) + b"\n")
                handle.flush()
                os.fsync(handle.fileno())
        for file_key, end in ends.items():
            self.state.marks[file_key].offset = end
        stale = (
            paths.segment.is_file()
            and self._stored_checkpoint(today).get("segment_bytes")
            != paths.segment.stat().st_size
        )
        if records or stale:
            self.state.day = today.isoformat()
            self._write_checkpoint(today, closed=False, file_name=paths.segment.name)
        elif closed:
            self.state.day = ""
        self._save_state()
        return SealResult(
            day=today,
            records=len(records),
            last_seq=self.state.seq,
            closed_days=tuple(closed),
        )
