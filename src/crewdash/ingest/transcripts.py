"""Transcript metadata: one ``transcript_meta`` row per Claude Code transcript line.

Only metadata is stored: model, usage, timestamps, ``cwd``, ``gitBranch``,
``isSidechain``, session and agent ids, request and entry ids, and the names
and ids of ``tool_use`` blocks. ``message.content`` itself is never stored
unless ``content.transcripts`` is true; its SHA-256 and byte length are always
written. The transcript key names come from observation and are unverified against documentation.

Sub-agent files (``<session>/subagents/agent-<agentId>.jsonl``) were seen to
start with ``agentId``, ``parentSessionId`` and ``parentLastUuid``; that header
is not documented, so its absence is handled: the agent id then comes from the
file name and the session from the folder, and no transcript lineage link is
made. With the header, ``parentLastUuid`` is looked up in the parent session's
main transcript and its other sub-agent files to find the parent agent (the
``transcript`` lineage step).
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from crewdash.config import IngestSettings
from crewdash.ingest.common import (
    SourceCounters,
    as_flag,
    as_str,
    as_uint,
    compact_json,
    parse_instant,
)
from crewdash.ingest.discovery import TranscriptFile, discover_transcripts
from crewdash.ingest.ids import (
    SOURCE_TRANSCRIPT,
    SUBAGENT_TOOLS,
    content_twin,
    derive_event_id,
)
from crewdash.ingest.lineage import LineageResolver, Link, lineage_batch
from crewdash.ingest.sink import Batch, Row
from crewdash.ingest.streams import TailedFile, poll_due
from crewdash.ingest.tail import RawLine, line_object, open_nofollow
from crewdash.ingest.watermark import Watermarks

LOG = logging.getLogger(__name__)

KIND: Final[str] = "transcripts"
TABLE: Final[str] = "transcript_meta"
MAX_LINES_PER_POLL: Final[int] = 5_000
UINT32_MAX: Final[int] = 2**32 - 1
PENDING_LINK_SECONDS: Final[float] = 600.0
"""How long an unresolved ``parentLastUuid`` is retried before giving up."""


@dataclass(frozen=True)
class Header:
    """The sub-agent header of a transcript file (all fields may be empty)."""

    agent_id: str
    parent_session_id: str
    parent_last_uuid: str


def _tool_blocks(content: object) -> tuple[list[str], list[str]]:
    """Return the names and ids of ``tool_use`` blocks, never their input."""
    names: list[str] = []
    ids: list[str] = []
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                names.append(as_str(block.get("name")))
                ids.append(as_str(block.get("id")))
    return names, ids


def _usage(message: Mapping[str, Any]) -> dict[str, int]:
    """Return the four token counts of a message's usage block (0 when absent)."""
    usage = message.get("usage")
    block = usage if isinstance(usage, dict) else {}
    keys = (
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    )
    return {key: as_uint(block.get(key)) or 0 for key in keys}


def _content_columns(content: object, keep_content: bool) -> Row:
    """Return the tool-block and message-content columns of one message.

    The content itself is kept only when ``keep_content`` is true; its SHA-256
    and byte length are always returned.
    """
    names, ids = _tool_blocks(content)
    sha, size = content_twin(content)
    return {
        "tool_names": names,
        "tool_use_ids": ids,
        "message_content": (
            compact_json(content) if keep_content and content is not None else None
        ),
        "message_content_sha256": sha,
        "message_content_bytes": min(size, UINT32_MAX),
    }


def transcript_row(
    file: TranscriptFile,
    line: RawLine,
    obj: Mapping[str, Any] | None,
    header: Header,
    keep_content: bool,
) -> Row:
    """Return the ``transcript_meta`` row of one transcript line."""
    data: Mapping[str, Any] = obj or {}
    raw_message = data.get("message")
    message: Mapping[str, Any] = raw_message if isinstance(raw_message, dict) else {}
    content = message.get("content")
    usage = _usage(message)
    ts = data.get("timestamp") if isinstance(data.get("timestamp"), str) else "unknown"
    session_id = (
        as_str(data.get("sessionId")) or header.parent_session_id or file.session_id
    )
    return {
        "event_id": line.event_id,
        "source": SOURCE_TRANSCRIPT,
        "source_path": file.rel,
        "line_no": line.line_no,
        "byte_offset": line.offset,
        "ts": ts,
        "ts_parsed": parse_instant(ts),
        "line_type": as_str(data.get("type")),
        "session_id": session_id,
        "agent_id": header.agent_id if file.is_subagent else "",
        "parent_session_id": header.parent_session_id if file.is_subagent else "",
        "parent_last_uuid": header.parent_last_uuid if file.is_subagent else "",
        "is_sidechain": as_flag(data.get("isSidechain")) or 0,
        "entry_uuid": as_str(data.get("uuid")),
        "parent_entry_uuid": as_str(data.get("parentUuid")),
        "request_id": as_str(data.get("requestId")),
        "claude_version": as_str(data.get("version")),
        "cwd": as_str(data.get("cwd")),
        "git_branch": as_str(data.get("gitBranch")),
        "model": as_str(message.get("model")),
        "stop_reason": as_str(message.get("stop_reason")),
        "input_tokens": usage["input_tokens"],
        "output_tokens": usage["output_tokens"],
        "cache_read_input_tokens": usage["cache_read_input_tokens"],
        "cache_creation_input_tokens": usage["cache_creation_input_tokens"],
        "input_tokens_total": usage["input_tokens"]
        + usage["cache_read_input_tokens"]
        + usage["cache_creation_input_tokens"],
        **_content_columns(content, keep_content),
        "is_subagent_file": int(file.is_subagent),
        "ingested_at": None,
    }


@dataclass(frozen=True)
class UuidMatch:
    """Where a ``parentLastUuid`` was found."""

    agent_id: str
    event_id: str
    spawn_ids: tuple[str, ...]


def find_uuid(
    path: Path, rel: str, agent_id: str, uuid: str, max_line_bytes: int
) -> UuidMatch | None:
    """Scan one transcript for the line whose ``uuid`` equals ``uuid``."""
    needle = uuid.encode("utf-8")
    try:
        handle = os.fdopen(open_nofollow(path), "rb")
    except OSError:
        return None
    with handle:
        for line_no, raw in enumerate(handle, start=1):
            if needle not in raw:
                continue
            body = raw[:-1] if raw.endswith(b"\n") else raw
            if len(body) > max_line_bytes:
                continue
            try:
                obj = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if not isinstance(obj, dict) or obj.get("uuid") != uuid:
                continue
            message = obj.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            spawns = tuple(
                block_id
                for name, block_id in zip(*_tool_blocks(content), strict=True)
                if name in SUBAGENT_TOOLS and block_id
            )
            return UuidMatch(
                agent_id=agent_id,
                event_id=derive_event_id(SOURCE_TRANSCRIPT, rel, line_no, body),
                spawn_ids=spawns,
            )
    return None


@dataclass
class PendingLink:
    """A sub-agent header whose parent line has not been found yet."""

    file: TranscriptFile
    header: Header
    header_event_id: str
    first_try: float


class TranscriptSource:  # pylint: disable=too-many-instance-attributes
    """Tail transcripts for metadata and resolve transcript lineage links."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        transcripts_dir: Path | None,
        settings: IngestSettings,
        watermarks: Watermarks,
        lineage: LineageResolver,
        *,
        keep_content: bool = False,
        max_lines: int = MAX_LINES_PER_POLL,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Follow ``transcripts_dir``; ``keep_content`` is ``content.transcripts``."""
        self._dir = transcripts_dir
        self._settings = settings
        self._watermarks = watermarks
        self._lineage = lineage
        self._keep_content = keep_content
        self._max_lines = max_lines
        self._monotonic = monotonic
        self._files: dict[str, tuple[TranscriptFile, TailedFile]] = {}
        self._pending: dict[tuple[str, str], PendingLink] = {}
        self.counters = SourceCounters()

    @property
    def name(self) -> str:
        """The source's short name (``ingest.transcripts`` in heartbeats)."""
        return "transcripts"

    def discover(self) -> None:
        """Pick up transcript files that appeared since the last scan."""
        for file in discover_transcripts(self._dir):
            if file.rel in self._files:
                continue
            tailed = TailedFile(KIND, file.rel, file.path, self._watermarks)
            self._files[file.rel] = (file, tailed)
            extra = tailed.extra
            if file.is_subagent and extra.get("header_seen"):
                if not extra.get("link_done"):
                    self._queue_link(file, tailed, as_str(extra.get("header_event_id")))

    def poll(self, has_capacity: Callable[[], bool] = lambda: True) -> list[Batch]:
        """Read new transcript lines; return metadata rows and lineage updates."""
        batches = poll_due(
            list(self._files.values()), has_capacity, self._read, self._failed
        )
        links = self._resolve_pending()
        if links:
            batches.append(lineage_batch(links))
        return batches

    def _failed(self, tailed: TailedFile, exc: OSError) -> None:
        """Count and log a transcript that cannot be read."""
        self.counters.count_error(exc)
        LOG.error("cannot read transcript %s: %s", tailed.path, exc)

    @staticmethod
    def _header(file: TranscriptFile, tailed: TailedFile) -> Header:
        """Return the header saved with the file's watermark (or path defaults)."""
        extra = tailed.extra
        return Header(
            agent_id=as_str(extra.get("agent_id")) or file.agent_id,
            parent_session_id=as_str(extra.get("parent_session_id")),
            parent_last_uuid=as_str(extra.get("parent_last_uuid")),
        )

    def _read(self, file: TranscriptFile, tailed: TailedFile) -> list[Batch]:
        """Read one transcript file (it is followed under ``file.rel``)."""
        result = tailed.read(
            source=SOURCE_TRANSCRIPT,
            max_line_bytes=self._settings.max_record_bytes,
            max_lines=self._max_lines,
        )
        if result is None:
            self._files.pop(file.rel, None)
            return []
        rows: list[Row] = []
        for line in result.lines:
            obj = line_object(line)
            if obj is None:
                self.counters.invalid += 1
                self.counters.oversized += int(line.oversized)
            if file.is_subagent and obj is not None and "agentId" in obj:
                if not tailed.extra.get("header_seen"):
                    self._capture_header(file, tailed, obj, line.event_id)
            row = transcript_row(
                file, line, obj, self._header(file, tailed), self._keep_content
            )
            rows.append(row)
        self.counters.rows += len(rows)
        if not result.lines:
            return []
        batches = [tailed.batch(TABLE, rows)]
        if file.is_subagent:
            links = self._ensure_agent(file, tailed, result.lines[0].event_id)
            if links:
                batches.append(lineage_batch(links))
        return batches

    def _ensure_agent(
        self, file: TranscriptFile, tailed: TailedFile, event_id: str
    ) -> list[Row]:
        """Give the sub-agent of a transcript file its lineage row (once).

        The row is ``ambiguous`` with no parent until the transcript lookup (or a
        stronger source) answers; the header's line is the evidence when seen.
        """
        header = self._header(file, tailed)
        evidence = as_str(tailed.extra.get("header_event_id")) or event_id
        session_id = header.parent_session_id or file.session_id
        return self._lineage.ensure_agent(session_id, header.agent_id, (evidence,))

    def _capture_header(
        self,
        file: TranscriptFile,
        tailed: TailedFile,
        obj: Mapping[str, Any],
        event_id: str,
    ) -> None:
        """Keep a sub-agent header and queue its transcript lineage lookup."""
        tailed.extra["header_seen"] = True
        tailed.extra["header_event_id"] = event_id
        tailed.extra["agent_id"] = as_str(obj.get("agentId")) or file.agent_id
        tailed.extra["parent_session_id"] = as_str(obj.get("parentSessionId"))
        tailed.extra["parent_last_uuid"] = as_str(obj.get("parentLastUuid"))
        self._queue_link(file, tailed, event_id)

    def _queue_link(
        self, file: TranscriptFile, tailed: TailedFile, event_id: str
    ) -> None:
        """Queue the transcript lineage lookup of a sub-agent with a header."""
        header = self._header(file, tailed)
        if not header.parent_last_uuid:
            return
        session_id = header.parent_session_id or file.session_id
        self._pending[(session_id, header.agent_id)] = PendingLink(
            file=file,
            header=header,
            header_event_id=event_id,
            first_try=self._monotonic(),
        )

    def _candidates(
        self, file: TranscriptFile, session_id: str
    ) -> list[TranscriptFile]:
        """Return the files that may hold the parent line, main transcript first."""
        if self._dir is None:
            return []
        project = self._dir / file.project_dir
        found: list[TranscriptFile] = []
        main = project / f"{session_id}.jsonl"
        found.append(
            TranscriptFile(
                path=main,
                rel=main.relative_to(self._dir).as_posix(),
                project_dir=file.project_dir,
                session_id=session_id,
                agent_id="",
                is_subagent=False,
            )
        )
        for other, _tailed in self._files.values():
            if (
                other.is_subagent
                and other.project_dir == file.project_dir
                and other.session_id == session_id
                and other.rel != file.rel
            ):
                found.append(other)
        return found

    def _resolve_pending(self) -> list[Row]:
        """Try to place every pending sub-agent under its parent."""
        emitted: list[Row] = []
        now = self._monotonic()
        for key, pending in list(self._pending.items()):
            session_id, agent_id = key
            match = None
            for candidate in self._candidates(pending.file, session_id):
                candidate_agent = candidate.agent_id
                if candidate.is_subagent:
                    tracked = self._files.get(candidate.rel)
                    if tracked is not None:
                        candidate_agent = self._header(*tracked).agent_id
                match = find_uuid(
                    candidate.path,
                    candidate.rel,
                    candidate_agent,
                    pending.header.parent_last_uuid,
                    self._settings.max_record_bytes,
                )
                if match is not None:
                    break
            if match is None:
                if now - pending.first_try > PENDING_LINK_SECONDS:
                    LOG.info("no parent line found for sub-agent %s", agent_id)
                    del self._pending[key]
                continue
            del self._pending[key]
            tracked = self._files.get(pending.file.rel)
            if tracked is not None:
                tracked[1].extra["link_done"] = True
            spawn = match.spawn_ids[0] if len(match.spawn_ids) == 1 else ""
            link = Link(
                "transcript",
                parent=match.agent_id,
                spawn=spawn,
                evidence=(pending.header_event_id, match.event_id),
            )
            emitted.extend(self._lineage.offer_link(session_id, agent_id, link))
        return emitted
