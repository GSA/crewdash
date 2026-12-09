"""Run-record snapshots: one ``run_records`` row each time ``run.json`` changes.

Workflows rewrite ``data/run.json`` in full, so the file is re-read when its
size, modification or change time, or inode changes, and a snapshot is stored
only when the SHA-256 of its bytes differs from the last stored one. A file
that does not parse is treated as a write in progress and stored (flagged
invalid) only when the same bytes are seen on two polls in a row.

``after_run_end`` is 1 when the run's ``run_end`` ledger line had already been
read when the snapshot was first seen and the snapshot's own ``updated`` stamp
is later than that line's ``ts`` (or either stamp cannot be parsed), so the
record written together with ``run_end`` is not flagged but a rewrite after the
run ended is (DET-22).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final

import jsonschema

from crewdash.config import IngestSettings
from crewdash.ingest.common import SourceCounters, as_str, as_uint, parse_instant
from crewdash.ingest.discovery import RunSource
from crewdash.ingest.ids import SOURCE_RUNRECORD, derive_event_id
from crewdash.ingest.ledger import RunEndTracker
from crewdash.ingest.sink import Batch, Row, rows_token
from crewdash.ingest.tail import open_nofollow, read_file_bytes
from crewdash.ingest.watermark import Watermarks

LOG = logging.getLogger(__name__)

KIND: Final[str] = "runrecord"
TABLE: Final[str] = "run_records"
RUN_SCHEMA: Final[str] = "upstream/run.schema.json"
MAX_REASONS: Final[int] = 20
UINT32_MAX: Final[int] = 2**32 - 1

Validator = Callable[[object], list[str]]


def find_contract(relative: str) -> Path | None:
    """Return ``contracts/<relative>`` from the nearest enclosing folder, if any."""
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "contracts" / relative
        if candidate.is_file():
            return candidate
    return None


def make_run_validator(schema_path: Path | None = None) -> Validator:
    """Return a validator for ``contracts/upstream/run.schema.json``.

    When the schema file is not shipped next to the code, every snapshot is
    stored with the reason ``schema_unavailable`` instead of being called valid.
    """
    path = schema_path or find_contract(RUN_SCHEMA)
    if path is None:
        LOG.error("contracts/%s not found; run records cannot be validated", RUN_SCHEMA)
        return lambda _doc: ["schema_unavailable"]
    schema = json.loads(path.read_text(encoding="utf-8"))
    checker = jsonschema.Draft202012Validator(schema)

    def validate(document: object) -> list[str]:
        reasons = {
            f"{'/'.join(str(p) for p in error.absolute_path) or '$'}:{error.validator}"
            for error in checker.iter_errors(document)
        }
        return sorted(reasons)[:MAX_REASONS]

    return validate


def _hash_file(path: Path) -> tuple[str, int]:
    """Return the SHA-256 and size of a file read in chunks."""
    digest = hashlib.sha256()
    size = 0
    with os.fdopen(open_nofollow(path), "rb") as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


@dataclass(frozen=True)
class Snapshot:
    """The bytes of one ``run.json`` read."""

    sha256: str
    size: int
    data: bytes | None


def _dict(value: object) -> dict[str, Any]:
    """Return ``value`` when it is a JSON object, otherwise an empty dict."""
    return value if isinstance(value, dict) else {}


def run_record_row(  # pylint: disable=too-many-locals
    run: RunSource,
    snapshot: Snapshot,
    document: object,
    reasons: list[str],
    ended: tuple[bool, datetime | None],
) -> Row:
    """Return the ``run_records`` row of one snapshot."""
    doc = _dict(document)
    record = _dict(doc.get("run"))
    workflow = _dict(record.get("workflow"))
    started = as_str(record.get("started"))
    ended_text = record.get("ended") if isinstance(record.get("ended"), str) else None
    created = doc.get("created") if isinstance(doc.get("created"), str) else "unknown"
    ts = doc.get("updated") if isinstance(doc.get("updated"), str) else "unknown"
    ts_parsed = parse_instant(ts)
    run_ended, run_end_ts = ended
    after_end = run_ended and (
        run_end_ts is None or ts_parsed is None or ts_parsed > run_end_ts
    )
    data = snapshot.data
    return {
        "event_id": derive_event_id(
            SOURCE_RUNRECORD, run.runrecord_rel, snapshot.sha256, data or b""
        ),
        "source": SOURCE_RUNRECORD,
        "project": run.project,
        "workflow": run.workflow,
        "run_id": run.run_id,
        "run_key": run.run_key,
        "source_path": run.runrecord_rel,
        "content_sha256": snapshot.sha256,
        "content_bytes": snapshot.size,
        "document": "" if data is None else data.decode("utf-8", errors="replace"),
        "schema_version": as_str(doc.get("schema_version")),
        "run_status": as_str(record.get("status")),
        "run_number": as_uint(record.get("run_number"), UINT32_MAX),
        "workflow_file": as_str(workflow.get("file")),
        "workflow_title": as_str(workflow.get("title")),
        "workflow_category": as_str(workflow.get("category")),
        "steps_declared": as_uint(workflow.get("steps_declared"), UINT32_MAX),
        "started": started,
        "started_parsed": parse_instant(started),
        "ended": ended_text,
        "ended_parsed": parse_instant(ended_text),
        "created": created,
        "ts": ts,
        "ts_parsed": ts_parsed,
        "valid": int(document is not None and not reasons),
        "invalid_reasons": reasons,
        "after_run_end": int(after_end),
        "ingested_at": None,
    }


def _decode(data: bytes) -> tuple[object | None, list[str]]:
    """Parse run.json bytes; return the document (or None) and reason codes."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None, ["not_utf8"]
    try:
        return json.loads(text), []
    except ValueError:
        return None, ["not_json"]


@dataclass
class _FollowedRecord:
    """One followed ``run.json``: its run, saved state, and last stat signature."""

    run: RunSource
    state: dict[str, Any]
    signature: tuple[int, int, int, int] | None = None


class RunRecordSource:
    """Snapshot every discovered ``run.json`` when its content changes."""

    def __init__(
        self,
        settings: IngestSettings,
        watermarks: Watermarks,
        tracker: RunEndTracker,
        validator: Validator | None = None,
    ) -> None:
        """Follow run records; ``validator`` defaults to the contract schema."""
        self._settings = settings
        self._watermarks = watermarks
        self._tracker = tracker
        self._validate = validator or make_run_validator()
        self._records: dict[str, _FollowedRecord] = {}
        self.counters = SourceCounters()

    @property
    def name(self) -> str:
        """The source's short name (``ingest.runrecord`` in heartbeats)."""
        return "runrecord"

    def track(self, run: RunSource) -> None:
        """Start following a run's record (once)."""
        if run.runrecord_path is None or run.runrecord_rel in self._records:
            return
        self._records[run.runrecord_rel] = _FollowedRecord(
            run=run, state=self._watermarks.load(KIND, run.runrecord_rel)
        )

    def poll(self, has_capacity: Callable[[], bool] = lambda: True) -> list[Batch]:
        """Snapshot every changed run record."""
        batches: list[Batch] = []
        for rel, record in list(self._records.items()):
            if not has_capacity():
                break
            try:
                batch = self._check(rel, record)
            except OSError as exc:
                self.counters.count_error(exc)
                LOG.error(
                    "cannot read run record %s: %s", record.run.runrecord_path, exc
                )
                continue
            if batch is not None:
                batches.append(batch)
        return batches

    def _read(self, path: Path) -> Snapshot:
        """Read ``run.json`` whole, or hash it when it is over the record limit."""
        data = read_file_bytes(path, self._settings.max_record_bytes)
        if data is None:
            digest, size = _hash_file(path)
            return Snapshot(sha256=digest, size=size, data=None)
        return Snapshot(
            sha256=hashlib.sha256(data).hexdigest(), size=len(data), data=data
        )

    def _check(self, rel: str, record: _FollowedRecord) -> Batch | None:
        """Return a snapshot batch when the record's content changed."""
        path = record.run.runrecord_path
        if path is None:
            return None
        try:
            info = os.stat(path, follow_symlinks=False)
        except FileNotFoundError:
            return None
        signature = (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)
        if record.signature == signature:
            return None
        record.signature = signature
        snapshot = self._read(path)
        state = record.state
        if snapshot.sha256 == state.get("content_sha256"):
            return None
        if snapshot.data is None:
            document, reasons = None, ["oversized"]
            self.counters.oversized += 1
        else:
            document, reasons = _decode(snapshot.data)
            if document is None and state.get("observed_sha256") != snapshot.sha256:
                state["observed_sha256"] = snapshot.sha256
                record.signature = None
                return None
            if document is not None:
                reasons = self._validate(document)
        row = run_record_row(
            record.run,
            snapshot,
            document,
            reasons,
            self._tracker.ended(record.run.run_key),
        )
        self.counters.rows += 1
        self.counters.invalid += 0 if row["valid"] else 1
        state["content_sha256"] = snapshot.sha256
        state.pop("observed_sha256", None)
        committed = dict(state)
        watermarks = self._watermarks

        def commit() -> None:
            watermarks.save(KIND, rel, committed)

        return Batch(
            table=TABLE, rows=[row], token=rows_token(TABLE, [row]), on_commit=commit
        )
