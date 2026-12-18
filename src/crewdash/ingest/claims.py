"""Run claims: ``spool/claims/<tag>.json``, written by ``crewdash run open``.

``crewdash claude`` gives every session a tag (``CREW_SESSION_TAG`` in its
environment and ``crew.session.tag`` in its OTel resource). A ``crewdash run
open <slug> [<id>]`` run by the agent inside that session inherits the tag
and writes a claim naming the run it opened; ``crewdash run close`` adds the
close time and status. Ingest reads the claims folder on every refresh and
attributes a session whose OTel records carry a claimed tag to that run: the
``declared`` attribution (``crewdash.ingest.attribution``).

A claim is read only when its file name is the tag, the tag is 16 lowercase
hex characters, ``schema_version`` is 1, and the project, workflow, and run id
hold the characters the launcher allows; anything else is logged once and
ignored, since the folder is written by the host and read by a container.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from crewdash.ingest.attribution import RunWindow
from crewdash.ingest.common import parse_instant
from crewdash.ingest.ids import derive_run_key

LOG = logging.getLogger(__name__)

CLAIMS_DIR: Final[tuple[str, str]] = ("spool", "claims")
"""The claims folder under the data home."""
UPLOADED_CLAIMS_DIR: Final[tuple[str, str, str]] = ("spool", "uploads", "claims")
"""Claims client installs uploaded through the intake; the intake rewrites
their project to the client token's scope (``crewdash.intake.uploads``)."""
SCHEMA_VERSION: Final[int] = 1
TAG: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{16}$")
"""The session tag ``crewdash claude`` generates."""
ATTR: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._:/-]+$")
"""What ``crewdash`` accepts for a project, slug, or run id."""


@dataclass(frozen=True)
class Claim:
    """One session's declared run.

    ``run`` is the run as attribution sees it before a derived row exists:
    its window is the claim's open and close times.
    """

    session_tag: str
    run: RunWindow
    status: str


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def parse_claim(tag: str, document: Mapping[str, Any]) -> Claim | None:
    """Return the claim of a parsed file, or None when it is not one."""
    if document.get("schema_version") != SCHEMA_VERSION:
        return None
    if _text(document.get("session_tag")) != tag:
        return None
    project = _text(document.get("project"))
    workflow = _text(document.get("workflow"))
    run_id = _text(document.get("run_id"))
    if not all(ATTR.match(value) for value in (project, workflow, run_id)):
        return None
    return Claim(
        session_tag=tag,
        run=RunWindow(
            project,
            workflow,
            run_id,
            derive_run_key(project, workflow, run_id),
            parse_instant(document.get("opened_at")),
            parse_instant(document.get("closed_at")),
        ),
        status=_text(document.get("status")),
    )


class ClaimsFolder:
    """Read the claims folder; a bad file is reported once until it changes."""

    def __init__(self, folder: Path | None) -> None:
        self._folder = folder
        self._reported: dict[str, float] = {}

    @property
    def folder(self) -> Path | None:
        """The claims folder (None when claims are not read)."""
        return self._folder

    def load(self) -> dict[str, Claim]:
        """Return the valid claims by tag ({} without a folder)."""
        if self._folder is None or not self._folder.is_dir():
            return {}
        claims: dict[str, Claim] = {}
        for path in sorted(self._folder.glob("*.json")):
            tag = path.name[: -len(".json")]
            if not TAG.match(tag):
                self._report(path, "name is not a session tag")
                continue
            try:
                document = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                self._report(path, f"unreadable: {exc}")
                continue
            claim = parse_claim(tag, document) if isinstance(document, dict) else None
            if claim is None:
                self._report(path, "not a version 1 claim")
                continue
            claims[tag] = claim
        return claims

    def _report(self, path: Path, why: str) -> None:
        """Warn once per file version."""
        try:
            stamp = path.stat().st_mtime
        except OSError:
            stamp = 0.0
        if self._reported.get(path.name) != stamp:
            self._reported[path.name] = stamp
            LOG.warning("claim %s ignored: %s", path.name, why)
