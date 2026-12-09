"""Watermarks: the committed read position of every ingest stream.

A watermark is written only after the rows read up to it have been stored, so
a restart (or a store outage) resumes from the last stored line and never skips
one. ``FileWatermarks`` keeps one small JSON file per stream under
``$CREWDASH_HOME/watermarks/<kind>/``, written atomically; ``MemoryWatermarks``
serves the backfill task, which re-reads every source from the start and must
not move the live service's watermarks.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

from crewdash.ingest.ids import stream_digest

LOG = logging.getLogger(__name__)


class Watermarks(Protocol):
    """Load and save the committed state of one stream."""

    def load(self, kind: str, stream: str) -> dict[str, Any]:
        """Return the saved state of a stream, or an empty dict."""

    def save(self, kind: str, stream: str, state: Mapping[str, Any]) -> None:
        """Persist the state of a stream."""


class MemoryWatermarks:
    """Watermarks held in memory only (backfill and tests)."""

    def __init__(self) -> None:
        """Start with no saved state."""
        self._states: dict[tuple[str, str], dict[str, Any]] = {}

    def load(self, kind: str, stream: str) -> dict[str, Any]:
        """Return a copy of the saved state, or an empty dict."""
        return dict(self._states.get((kind, stream), {}))

    def save(self, kind: str, stream: str, state: Mapping[str, Any]) -> None:
        """Keep a copy of the state."""
        self._states[(kind, stream)] = dict(state)


class FileWatermarks:
    """One JSON file per stream under ``<root>/<kind>/``, replaced atomically."""

    def __init__(self, root: Path) -> None:
        """Use ``root`` (normally ``$CREWDASH_HOME/watermarks``)."""
        self._root = root

    def _path(self, kind: str, stream: str) -> Path:
        """Return the file that holds one stream's state."""
        if not kind.isidentifier():
            raise ValueError(f"invalid watermark kind: {kind!r}")
        return self._root / kind / f"{stream_digest(stream)}.json"

    def load(self, kind: str, stream: str) -> dict[str, Any]:
        """Return the saved state; a missing file means "from the start".

        A file that cannot be parsed is reported and treated as missing, so the
        stream is re-read from the start; the deterministic ``event_id`` keeps
        that re-read from storing duplicates.
        """
        path = self._path(kind, stream)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            LOG.error("watermark %s is not valid JSON (%s); re-reading", path, exc)
            return {}
        if not isinstance(data, dict) or data.get("stream") != stream:
            LOG.error("watermark %s does not belong to its stream; re-reading", path)
            return {}
        state = data.get("state")
        return dict(state) if isinstance(state, dict) else {}

    def save(self, kind: str, stream: str, state: Mapping[str, Any]) -> None:
        """Write the state to a temporary file and rename it into place."""
        path = self._path(kind, stream)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"stream": stream, "state": dict(state)}, sort_keys=True, ensure_ascii=False
        )
        handle, tmp_name = tempfile.mkstemp(
            dir=path.parent, prefix=".wm-", suffix=".tmp"
        )
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as tmp:
                tmp.write(payload)
            os.replace(tmp_name, path)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise
