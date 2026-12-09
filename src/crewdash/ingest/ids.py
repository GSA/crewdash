"""Byte-level identifiers and hashes the ingest service applies.

The reference rules live in ``contracts/interfaces.py`` (``derive_key``,
``derive_workflow_key``, ``derive_run_key``, ``derive_event_id``,
``normalize_for_hash``, ``content_twin``, and ``LINK_METHOD_RANK``); this module
imports and re-exports them, so every component hashes with the same code. The app
image puts ``/opt/crewdash`` on ``PYTHONPATH``, so ``contracts.interfaces``
imports at run time. Defined here: the source names, the sub-agent tool names,
``event_id_head`` and ``derive_event_id_chunks`` (the same ``event_id`` computed
over a record read in chunks), and ``stream_digest``.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from typing import Final

from contracts.interfaces import (
    KEY_HEX_CHARS,
    KEY_SEPARATOR,
    LINK_METHOD_RANK,
    content_twin,
    derive_event_id,
    derive_key,
    derive_run_key,
    derive_workflow_key,
    normalize_for_hash,
)

__all__ = [
    "KEY_HEX_CHARS",
    "KEY_SEPARATOR",
    "LINK_METHOD_RANK",
    "SOURCE_HOOK",
    "SOURCE_LEDGER",
    "SOURCE_OTEL",
    "SOURCE_RUNRECORD",
    "SOURCE_TRANSCRIPT",
    "SUBAGENT_TOOLS",
    "content_twin",
    "derive_event_id",
    "derive_event_id_chunks",
    "derive_key",
    "derive_run_key",
    "derive_workflow_key",
    "event_id_head",
    "normalize_for_hash",
    "stream_digest",
]

SOURCE_LEDGER: Final[str] = "ledger"
SOURCE_RUNRECORD: Final[str] = "runrecord"
SOURCE_HOOK: Final[str] = "hook"
SOURCE_TRANSCRIPT: Final[str] = "transcript"
SOURCE_OTEL: Final[str] = "otel"

SUBAGENT_TOOLS: Final[frozenset[str]] = frozenset({"Agent", "Task"})
"""The sub-agent spawning tool: ``Agent``, renamed from ``Task`` in v2.1.63."""


def event_id_head(source: str, stream: str, position: int | str) -> bytes:
    """Return the bytes hashed before the raw record in ``derive_event_id``."""
    head = "".join(f"{part}{KEY_SEPARATOR}" for part in (source, stream, str(position)))
    return head.encode("utf-8")


def derive_event_id_chunks(
    source: str, stream: str, position: int | str, chunks: Iterable[bytes]
) -> str:
    """Return ``derive_event_id`` over raw bytes given as consecutive chunks."""
    digest = hashlib.sha256(event_id_head(source, stream, position))
    for chunk in chunks:
        digest.update(chunk)
    return digest.hexdigest()


def stream_digest(stream: str) -> str:
    """Return a file-name-safe digest of a stream name (watermark file names)."""
    return hashlib.sha256(stream.encode("utf-8")).hexdigest()[:32]
