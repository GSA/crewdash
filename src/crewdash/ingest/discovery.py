"""Find the file sources ingest reads, without following symlinks.

* Run sources: ``<project>/runs/<workflow>/<run-id>/events.jsonl`` and
  ``.../data/run.json`` under each workspace root. ``crew.project`` is the
  workspace-relative folder that holds ``runs/`` (the root's own name when the
  root itself holds it). The search descends at most
  ``ingest.discovery_max_depth`` folders below a root and skips hidden folders.
* Mirrored runs: the same layout under ``<data home>/spool/runs``, where the
  host's ``crewdash run``, ``runlog``, and ``claude --workflow`` commands copy
  the ledger of a project folder outside every workspace root. Their paths are
  named ``spool/runs/<project>/runs/...``, so they never share a stream name
  (and watermark) with a workspace project of the same name.
* Transcripts: ``<transcripts>/<project>/<session>.jsonl`` and sub-agent files
  ``<transcripts>/<project>/<session>/subagents/agent-<agentId>.jsonl``.
* Spool files: regular ``*.jsonl`` files directly inside a spool folder.

Every directory entry is checked with ``follow_symlinks=False``: a symlinked
folder or file is never entered or read.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from crewdash.ingest.ids import derive_run_key

LOG = logging.getLogger(__name__)

RUNS_DIR: Final[str] = "runs"
LEDGER_FILE: Final[str] = "events.jsonl"
RUN_RECORD_PARTS: Final[tuple[str, str]] = ("data", "run.json")
SKIPPED_DIRS: Final[frozenset[str]] = frozenset({"node_modules", "__pycache__"})
SUBAGENTS_DIR: Final[str] = "subagents"
SUBAGENT_PREFIX: Final[str] = "agent-"
JSONL_SUFFIX: Final[str] = ".jsonl"
SPOOL_SUFFIXES: Final[tuple[str, ...]] = (".jsonl", ".json", ".ndjson")
SPOOL_RUNS_DIR: Final[tuple[str, str]] = ("spool", "runs")
"""The mirrored-runs folder under the data home, and the prefix of its paths."""
UPLOADED_RUNS_DIR: Final[tuple[str, str, str]] = ("spool", "uploads", "runs")
"""Runs client installs uploaded through the intake (``crewdash.intake.uploads``),
in the mirrored-runs layout: ``spool/uploads/runs/<scope>/runs/...``."""


@dataclass(frozen=True)
class RunFile:
    """One of a run's two files: its path (None when absent), root-relative name."""

    path: Path | None
    rel: str


@dataclass(frozen=True)
class RunSource:
    """One run folder and its two files (either may be absent)."""

    root: Path
    project: str
    workflow: str
    run_id: str
    run_key: str
    ledger: RunFile
    runrecord: RunFile

    @property
    def ledger_path(self) -> Path | None:
        """The run's ``events.jsonl`` (None when absent)."""
        return self.ledger.path

    @property
    def ledger_rel(self) -> str:
        """The ledger's path relative to the workspace root."""
        return self.ledger.rel

    @property
    def runrecord_path(self) -> Path | None:
        """The run's ``data/run.json`` (None when absent)."""
        return self.runrecord.path

    @property
    def runrecord_rel(self) -> str:
        """The run record's path relative to the workspace root."""
        return self.runrecord.rel


@dataclass(frozen=True)
class TranscriptFile:
    """One Claude Code transcript file (a main session or a sub-agent)."""

    path: Path
    rel: str
    project_dir: str
    session_id: str
    agent_id: str
    is_subagent: bool


def _dirs(path: Path) -> Iterator[os.DirEntry[str]]:
    """Yield real (non-symlink) sub-directories of ``path``, sorted by name."""
    try:
        with os.scandir(path) as entries:
            found = [e for e in entries if e.is_dir(follow_symlinks=False)]
    except OSError as exc:
        LOG.warning("cannot list %s: %s", path, exc)
        return
    yield from sorted(found, key=lambda e: e.name)


def _is_file(path: Path) -> bool:
    """Return True for a regular file that is not a symlink."""
    try:
        return path.is_file() and not path.is_symlink()
    except OSError:
        return False


def _is_real_dir(path: Path) -> bool:
    """Return True for a directory that is not a symlink."""
    try:
        return path.is_dir() and not path.is_symlink()
    except OSError:
        return False


def find_runs_dirs(root: Path, max_depth: int) -> list[tuple[str, Path]]:
    """Return ``(project, runs_dir)`` pairs under ``root`` within ``max_depth``.

    Depth counts folders below the root: a ``runs`` folder directly inside the
    root is at depth 1, ``<root>/a/runs`` at depth 2.
    """
    if not _is_real_dir(root):
        LOG.warning("workspace root %s is not a readable folder", root)
        return []
    found: list[tuple[str, Path]] = []
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        folder, depth = stack.pop()
        if depth >= max_depth:
            continue
        children = list(_dirs(folder))
        for entry in children:
            if entry.name == RUNS_DIR:
                rel = Path(folder).relative_to(root).as_posix()
                project = root.name if rel in ("", ".") else rel
                found.append((project, Path(entry.path)))
        for entry in reversed(children):
            if entry.name == RUNS_DIR or entry.name.startswith("."):
                continue
            if entry.name in SKIPPED_DIRS:
                continue
            stack.append((Path(entry.path), depth + 1))
    return sorted(found, key=lambda item: (item[0], str(item[1])))


def _run_source(
    root: Path,
    project: str,
    workflow: str,
    run_entry: os.DirEntry[str],
    prefix: str = "",
) -> RunSource | None:
    """Return the run of one run folder, or None when it holds neither file.

    ``prefix`` is put before the root-relative file names (``spool/runs/`` for
    mirrored runs).
    """
    run_dir = Path(run_entry.path)
    ledger = run_dir / LEDGER_FILE
    record_dir = run_dir / RUN_RECORD_PARTS[0]
    record = record_dir / RUN_RECORD_PARTS[1]
    has_ledger = _is_file(ledger)
    has_record = _is_real_dir(record_dir) and _is_file(record)
    if not has_ledger and not has_record:
        return None
    run_id = run_entry.name
    return RunSource(
        root=root,
        project=project,
        workflow=workflow,
        run_id=run_id,
        run_key=derive_run_key(project, workflow, run_id),
        ledger=RunFile(
            path=ledger if has_ledger else None,
            rel=prefix + ledger.relative_to(root).as_posix(),
        ),
        runrecord=RunFile(
            path=record if has_record else None,
            rel=prefix + record.relative_to(root).as_posix(),
        ),
    )


def discover_runs(
    roots: tuple[Path, ...],
    max_depth: int,
    spool_runs: Path | None = None,
    uploaded_runs: Path | None = None,
) -> list[RunSource]:
    """Return every run folder under the workspace roots, then the mirrored ones.

    ``spool_runs`` is the data home's ``spool/runs`` folder and
    ``uploaded_runs`` its ``spool/uploads/runs``; a missing folder holds no
    runs and is not logged.
    """
    sources = [(root, "") for root in roots]
    if spool_runs is not None and _is_real_dir(spool_runs):
        sources.append((spool_runs, "/".join(SPOOL_RUNS_DIR) + "/"))
    if uploaded_runs is not None and _is_real_dir(uploaded_runs):
        sources.append((uploaded_runs, "/".join(UPLOADED_RUNS_DIR) + "/"))
    runs: list[RunSource] = []
    for root, prefix in sources:
        for project, runs_dir in find_runs_dirs(root, max_depth):
            for workflow_entry in _dirs(runs_dir):
                for run_entry in _dirs(Path(workflow_entry.path)):
                    run = _run_source(
                        root, project, workflow_entry.name, run_entry, prefix
                    )
                    if run is not None:
                        runs.append(run)
    return runs


def discover_transcripts(transcripts_dir: Path | None) -> list[TranscriptFile]:
    """Return main and sub-agent transcript files under the transcripts folder."""
    if transcripts_dir is None or not _is_real_dir(transcripts_dir):
        return []
    files: list[TranscriptFile] = []
    for project_entry in _dirs(transcripts_dir):
        project_dir = Path(project_entry.path)
        try:
            with os.scandir(project_dir) as entries:
                listed = sorted(entries, key=lambda e: e.name)
        except OSError as exc:
            LOG.warning("cannot list %s: %s", project_dir, exc)
            continue
        for entry in listed:
            path = Path(entry.path)
            if entry.is_file(follow_symlinks=False) and entry.name.endswith(
                JSONL_SUFFIX
            ):
                files.append(
                    TranscriptFile(
                        path=path,
                        rel=path.relative_to(transcripts_dir).as_posix(),
                        project_dir=project_entry.name,
                        session_id=entry.name[: -len(JSONL_SUFFIX)],
                        agent_id="",
                        is_subagent=False,
                    )
                )
            elif entry.is_dir(follow_symlinks=False):
                files.extend(_subagent_files(transcripts_dir, project_entry.name, path))
    return files


def _subagent_files(
    transcripts_dir: Path, project_dir: str, session_dir: Path
) -> list[TranscriptFile]:
    """Return the sub-agent transcripts of one session folder."""
    subagents = session_dir / SUBAGENTS_DIR
    if not _is_real_dir(subagents):
        return []
    found: list[TranscriptFile] = []
    try:
        with os.scandir(subagents) as entries:
            listed = sorted(entries, key=lambda e: e.name)
    except OSError as exc:
        LOG.warning("cannot list %s: %s", subagents, exc)
        return []
    for entry in listed:
        name = entry.name
        if not entry.is_file(follow_symlinks=False) or not name.endswith(JSONL_SUFFIX):
            continue
        stem = name[: -len(JSONL_SUFFIX)]
        agent_id = (
            stem[len(SUBAGENT_PREFIX) :] if stem.startswith(SUBAGENT_PREFIX) else stem
        )
        path = Path(entry.path)
        found.append(
            TranscriptFile(
                path=path,
                rel=path.relative_to(transcripts_dir).as_posix(),
                project_dir=project_dir,
                session_id=session_dir.name,
                agent_id=agent_id,
                is_subagent=True,
            )
        )
    return found


def discover_spool(spool_dir: Path) -> list[Path]:
    """Return the regular spool files directly inside ``spool_dir``, by name."""
    if not _is_real_dir(spool_dir):
        return []
    try:
        with os.scandir(spool_dir) as entries:
            files = [
                Path(e.path)
                for e in entries
                if e.is_file(follow_symlinks=False)
                and e.name.endswith(SPOOL_SUFFIXES)
                and not e.name.startswith(".")
            ]
    except OSError as exc:
        LOG.warning("cannot list %s: %s", spool_dir, exc)
        return []
    return sorted(files, key=lambda p: p.name)
