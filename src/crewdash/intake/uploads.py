"""Run uploads from client-only installs: ledgers and claims, written for ingest.

A client whose files the stack cannot read sends, with a client token
(``crewdash.common.client_tokens``):

* ``POST /v1/runs/ledger?workflow=<w>&run_id=<id>&offset=<n>`` with an
  ``application/x-ndjson`` body: complete ledger lines to append at byte
  ``offset`` of the run's ledger. The reply is ``{"size": <n>}``, the
  ledger's length afterwards; an ``offset`` that is not the current length is
  refused with ``409`` and the current length, so the client resends from
  there. Uploads are therefore append-only and safe to repeat.
* ``POST /v1/runs/claim?tag=<session tag>`` with the claim document
  ``crewdash run open`` writes (``crewdash.ingest.claims``).
* ``GET /v1/runs/token``: who the token is (``{"name", "scope"}``), for
  ``crewdash doctor`` on the client.

Everything lands under ``<data home>/spool/uploads/``:
``runs/<scope>/runs/<workflow>/<run id>/events.jsonl`` (the mirrored-runs
layout ``crewdash.ingest.discovery`` already reads) and
``claims/<tag>.json``. The folder comes from the token's scope, never from
the request, and each ledger line is checked against
``contracts/event.schema.json`` before anything is written.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from crewdash.common.client_tokens import ClientToken

UPLOADS_DIR: Final[tuple[str, str]] = ("spool", "uploads")
RUNS_DIR: Final[str] = "runs"
CLAIMS_DIR: Final[str] = "claims"
ACCEPTED_FILE: Final[str] = "accepted.jsonl"
MAX_UPLOAD_BYTES: Final[int] = 1024 * 1024
"""The largest upload body; a client sends a longer backlog in parts."""
MAX_LINE_BYTES: Final[int] = 64 * 1024
MAX_LEDGER_BYTES: Final[int] = 64 * 1024 * 1024
"""A run ledger may not grow past this through uploads."""
NAME: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
"""A workflow slug or run id as one folder name (no separators, no leading dot)."""
TAG: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{16}$")
STEP: Final[re.Pattern[str]] = re.compile(r"^(run|step-[0-9]{2,})$")
LINE_KEYS: Final[frozenset[str]] = frozenset(
    {"ts", "level", "step", "event", "message", "detail"}
)
REQUIRED_KEYS: Final[frozenset[str]] = frozenset({"ts", "level", "step", "event", "message"})


class UploadRefused(Exception):
    """An upload that is refused; ``status`` is the HTTP status to answer."""

    def __init__(self, status: int, kind: str, detail: str, size: int | None = None) -> None:
        super().__init__(detail)
        self.status = status
        self.kind = kind
        self.detail = detail
        self.size = size


@dataclass(frozen=True)
class Vocabulary:
    """The ledger values ``contracts/event.schema.json`` accepts."""

    events: frozenset[str]
    levels: frozenset[str]

    @classmethod
    def from_schema(cls, path: Path) -> Vocabulary:
        """Read the event and level enums from the ledger schema."""
        schema = json.loads(path.read_text(encoding="utf-8"))
        properties = schema["properties"]
        return cls(
            frozenset(properties["event"]["enum"]),
            frozenset(properties["level"]["enum"]),
        )


def _check_name(what: str, value: str | None) -> str:
    if value is None or not NAME.match(value) or value in {".", ".."}:
        raise UploadRefused(400, "upload_invalid", f"{what} is missing or not allowed")
    return value


def _no_links(base: Path, target: Path) -> None:
    """Refuse a target that is outside ``base`` or reached through a symlink."""
    try:
        relative = target.relative_to(base)
    except ValueError as exc:
        raise UploadRefused(400, "upload_invalid", "path outside the uploads folder") from exc
    current = base
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise UploadRefused(400, "upload_invalid", "a symlink in the upload path")


class UploadStore:
    """Validate uploads and write them under ``spool/uploads``."""

    def __init__(self, data_home: Path, vocabulary: Vocabulary) -> None:
        self.base = data_home.joinpath(*UPLOADS_DIR)
        self.vocabulary = vocabulary
        self._lock = threading.Lock()

    # ------------------------------------------------------------ paths

    def ledger_path(self, token: ClientToken, workflow: str, run_id: str) -> Path:
        """Return the run's ledger under the token's scope."""
        return (
            self.base / RUNS_DIR / token.scope / RUNS_DIR / workflow / run_id / "events.jsonl"
        )

    # ------------------------------------------------------------ ledger

    def _check_lines(self, body: bytes, starts_run: bool) -> tuple[int, bool]:
        """Validate the body's lines; return (line count, whether it ends the run)."""
        if not body.endswith(b"\n"):
            raise UploadRefused(400, "upload_invalid", "the body must end with a newline")
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise UploadRefused(400, "upload_invalid", "the body is not UTF-8") from exc
        lines = text.split("\n")[:-1]
        ends = False
        for number, line in enumerate(lines, start=1):
            if len(line.encode("utf-8")) > MAX_LINE_BYTES:
                raise UploadRefused(400, "upload_invalid", f"line {number} is too long")
            try:
                record = json.loads(line)
            except ValueError as exc:
                raise UploadRefused(400, "upload_invalid", f"line {number} is not JSON") from exc
            self._check_record(number, record)
            if number == 1 and starts_run and record["event"] != "run_start":
                raise UploadRefused(
                    400, "upload_invalid", "a new ledger must start with run_start"
                )
            if ends:
                raise UploadRefused(400, "upload_invalid", "lines after run_end")
            ends = record["event"] == "run_end"
        return len(lines), ends

    def _check_record(self, number: int, record: Any) -> None:
        where = f"line {number}"
        if not isinstance(record, dict):
            raise UploadRefused(400, "upload_invalid", f"{where} is not a JSON object")
        keys = set(record)
        if not REQUIRED_KEYS <= keys or not keys <= LINE_KEYS:
            raise UploadRefused(400, "upload_invalid", f"{where} has missing or extra fields")
        if record["event"] not in self.vocabulary.events:
            raise UploadRefused(400, "upload_invalid", f"{where}: unknown event")
        if record["level"] not in self.vocabulary.levels:
            raise UploadRefused(400, "upload_invalid", f"{where}: unknown level")
        if not isinstance(record["step"], str) or not STEP.match(record["step"]):
            raise UploadRefused(400, "upload_invalid", f"{where}: step is not run or step-NN")
        if not isinstance(record["message"], str) or not isinstance(record["ts"], str):
            raise UploadRefused(400, "upload_invalid", f"{where}: ts and message are text")
        if record.get("detail") is not None and not isinstance(record["detail"], dict):
            raise UploadRefused(400, "upload_invalid", f"{where}: detail is not an object")

    def append_ledger(
        self,
        token: ClientToken,
        workflow: str | None,
        run_id: str | None,
        offset: str | None,
        body: bytes,
    ) -> int:
        """Append ``body`` at ``offset``; return the ledger's new length."""
        workflow = _check_name("workflow", workflow)
        run_id = _check_name("run_id", run_id)
        if offset is None or not offset.isdigit():
            raise UploadRefused(400, "upload_invalid", "offset is missing or not a number")
        at = int(offset)
        path = self.ledger_path(token, workflow, run_id)
        _no_links(self.base, path)
        with self._lock:
            size = path.stat().st_size if path.exists() else 0
            if at != size:
                raise UploadRefused(409, "upload_conflict", "offset is not the ledger length", size)
            if not body:
                return size
            if size + len(body) > MAX_LEDGER_BYTES:
                raise UploadRefused(413, "upload_too_large", "the ledger would exceed its cap")
            if size and b'"event":"run_end"' in path.read_bytes().replace(b" ", b""):
                raise UploadRefused(409, "upload_closed", "the run is closed", size)
            count, _ = self._check_lines(body, starts_run=size == 0)
            path.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(path, flags, 0o644)
            try:
                view = memoryview(body)
                while view:
                    view = view[os.write(descriptor, view) :]
            finally:
                os.close(descriptor)
            new_size = size + len(body)
            self._record(
                token,
                "ledger",
                workflow=workflow,
                run_id=run_id,
                offset=size,
                bytes=len(body),
                lines=count,
                sha256=hashlib.sha256(body).hexdigest(),
            )
            return new_size

    # ------------------------------------------------------------ claims

    def write_claim(self, token: ClientToken, tag: str | None, body: bytes) -> None:
        """Write the session's claim, filed under the token's scope."""
        if tag is None or not TAG.match(tag):
            raise UploadRefused(400, "upload_invalid", "tag is missing or not a session tag")
        try:
            document = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise UploadRefused(400, "upload_invalid", "the claim is not JSON") from exc
        if not isinstance(document, dict) or document.get("schema_version") != 1:
            raise UploadRefused(400, "upload_invalid", "the claim is not schema_version 1")
        if document.get("session_tag") != tag:
            raise UploadRefused(400, "upload_invalid", "session_tag does not match tag")
        workflow = _check_name("workflow", document.get("workflow"))
        run_id = _check_name("run_id", document.get("run_id"))
        for key in ("opened_at", "status"):
            if not isinstance(document.get(key), str):
                raise UploadRefused(400, "upload_invalid", f"{key} is not text")
        closed = document.get("closed_at")
        if closed is not None and not isinstance(closed, str):
            raise UploadRefused(400, "upload_invalid", "closed_at is not text or null")
        if not self.ledger_path(token, workflow, run_id).exists():
            raise UploadRefused(409, "upload_no_run", "upload the run's ledger first")
        path = self.base / CLAIMS_DIR / f"{tag}.json"
        _no_links(self.base, path)
        claim = {
            "schema_version": 1,
            "session_tag": tag,
            "project": token.scope,
            "project_dir": "",
            "workflow": workflow,
            "run_id": run_id,
            "opened_at": document["opened_at"],
            "closed_at": closed,
            "status": document["status"],
        }
        with self._lock:
            if path.exists():
                try:
                    existing = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    existing = {}
                if existing.get("project") != token.scope:
                    raise UploadRefused(403, "upload_forbidden", "the claim belongs to another client")
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(path.name + ".tmp")
            temporary.write_text(json.dumps(claim, separators=(",", ":")) + "\n", encoding="utf-8")
            os.replace(temporary, path)
            self._record(token, "claim", tag=tag, workflow=workflow, run_id=run_id)

    # ------------------------------------------------------------ record

    def _record(self, token: ClientToken, kind: str, **fields: object) -> None:
        """Append one line per accepted upload (no ledger content)."""
        line = {
            "received": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "kind": kind,
            "token": token.name,
            "scope": token.scope,
            **fields,
        }
        self.base.mkdir(parents=True, exist_ok=True)
        with open(self.base / ACCEPTED_FILE, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(line, separators=(",", ":")) + "\n")
