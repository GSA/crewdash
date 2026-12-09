"""Which run a Claude Code session worked on (``sessions.attribution``).

``attribute`` links a session to a run by, in order:

1. a run the session declared: ``crewdash run open`` run inside the session
   wrote a claim for the session's tag (``crewdash.ingest.claims``), the
   ``declared`` attribution;
2. its launch resource attributes (``crew.run.id`` with ``crew.workflow`` and
   ``crew.project`` when set), the ``resource`` attribution;
3. any working folder the session reported under a run's project folder,
   with the session's time window overlapping the run's: the ``cwd_window``
   attribution. The most specific project wins; among several runs of that
   project, the run open at the session's last event, then the latest
   started.
4. Otherwise the session stays ``unattributed``.

Split out of ``crewdash.ingest.derived`` on 2026-10-17, when the folder step
was amended to use every folder a session reported (it used only the first)
and to choose between runs of one project instead of leaving the session
unattributed; the declared step was added the same day.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from crewdash.ingest.derived_values import EPOCH


@dataclass(frozen=True)
class RunWindow:
    """What attribution needs to know about a run."""

    project: str
    workflow: str
    run_id: str
    run_key: str
    started: datetime | None
    ended: datetime | None


@dataclass(frozen=True)
class OtelSummary:  # pylint: disable=too-many-instance-attributes
    """One session's OTel log facts, deduplicated on ``event.sequence``."""

    api_errors: int = 0
    rejects: int = 0
    api_requests: int = 0
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_creation: int = 0
    version: str = ""
    run_id: str = ""
    workflow: str = ""
    project: str = ""
    session_tag: str = ""
    first_ts: datetime | None = None
    last_ts: datetime | None = None


def _components(path: str) -> list[str]:
    """Return the non-empty components of a POSIX or Windows path."""
    return [part for part in path.replace("\\", "/").split("/") if part]


def project_match(cwd: str, project: str) -> int:
    """Return how many components of ``project`` place ``cwd`` under it (0: none).

    The session ``cwd`` is a host path and the project a workspace-relative one,
    so the project's components must appear in order, contiguously, in ``cwd``.
    """
    have, want = _components(cwd), _components(project)
    if not want or len(want) > len(have):
        return 0
    for start in range(len(have) - len(want) + 1):
        if have[start : start + len(want)] == want:
            return len(want)
    return 0


def _overlaps(run: RunWindow, start: datetime, end: datetime) -> bool:
    """Return True when a session window overlaps a run window."""
    if run.started is None:
        return False
    run_end = run.ended or datetime.max.replace(tzinfo=UTC)
    return start <= run_end and end >= run.started


def _most_specific(cwds: Sequence[str], runs: Sequence[RunWindow]) -> list[RunWindow]:
    """Keep the runs whose project matches one of ``cwds`` with the most components.

    A session reports every folder it worked in; the match with the most
    project components, over all of them, wins. A session started at a repo
    root that then works in ``<root>/<project>`` matches that project.
    """
    scored = [
        (max((project_match(cwd, run.project) for cwd in cwds), default=0), run)
        for run in runs
    ]
    best = max((score for score, _ in scored), default=0)
    return [run for score, run in scored if score and score == best]


def _current(candidates: Sequence[RunWindow], moment: datetime) -> RunWindow | None:
    """Pick one of several equally specific runs: the run open at ``moment``.

    ``moment`` is the session's last event. A session that outlives a run and
    goes on with its rerun belongs to the rerun; a run that was never closed
    (no run_end, no record update) loses to a run started after it. Among the
    runs open at that moment, the latest started wins.
    """
    if not candidates:
        return None
    open_then = [run for run in candidates if _overlaps(run, moment, moment)]
    pool = open_then or list(candidates)
    return max(pool, key=lambda run: (run.started or EPOCH, run.run_key))


def attribute(
    otel: OtelSummary | None,
    cwds: Sequence[str],
    window: tuple[datetime, datetime] | None,
    runs: Sequence[RunWindow],
    declared: RunWindow | None = None,
) -> tuple[str, RunWindow | None]:
    """Return (attribution, run): declared, then resource, then folders and time.

    ``declared`` is the run the session's claim names, when it has one. ``cwds``
    are the folders the session reported, first seen first. The cwd_window
    step keeps the runs open during the session whose project the session
    worked in; with several equally specific runs, the one open at the
    session's last event (then the latest started) is chosen.
    """
    if declared is not None:
        return "declared", declared
    if otel is not None and otel.run_id:
        candidates = [
            run
            for run in runs
            if run.run_id == otel.run_id
            and (not otel.workflow or run.workflow == otel.workflow)
            and (not otel.project or run.project == otel.project)
        ]
        if len(candidates) > 1 and cwds:
            candidates = _most_specific(cwds, candidates)
        if len(candidates) == 1:
            return "resource", candidates[0]
    if cwds and window is not None:
        overlapping = [run for run in runs if _overlaps(run, window[0], window[1])]
        chosen = _current(_most_specific(cwds, overlapping), window[1])
        if chosen is not None:
            return "cwd_window", chosen
    return "unattributed", None
