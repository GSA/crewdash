"""Scheduled backups: a weekly store backup and a daily archive copy.

The Architecture's retention table keeps a weekly store backup and a daily
copy of the audit archive, the last ``retention.backups_keep`` of each. The
sealer service (``crewdash-svc sealer``) calls :func:`run_due` about once a
minute; this module decides what is due and runs it.

* ``weekly``: a full store backup (``store.backup.backup``, which includes an
  archive copy), once per ISO week (UTC).
* ``archive_daily``: a standalone archive copy (``store.backup.archive_copy``),
  once per UTC day. A weekly backup that succeeded the same cycle covers it.

The last success and the last attempt of each task are kept in
``<backups>/.backup_schedule.json``, written after every task, so a restart
neither repeats a slot that ran nor skips one that did not. A failed task is
retried an hour after its attempt. Each run returns a :class:`RunOutcome`,
which :func:`health_row` turns into a ``pipeline_health`` reading (component
``backup``, check ``weekly`` or ``archive_daily``, the row or file count as
the value, the duration in the detail). A failure is logged and reported,
never raised, so it cannot stop the sealing.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from crewdash.common.columns import PIPELINE_HEALTH_COLUMNS
from crewdash.store.backup import archive_copy, backup
from crewdash.store.client import ChClient

LOG = logging.getLogger(__name__)

TASK_WEEKLY: Final[str] = "weekly"
TASK_ARCHIVE: Final[str] = "archive_daily"
TASKS: Final[tuple[str, ...]] = (TASK_WEEKLY, TASK_ARCHIVE)
STATE_FILE: Final[str] = ".backup_schedule.json"
STATE_VERSION: Final[int] = 1
RETRY_AFTER: Final[timedelta] = timedelta(hours=1)
HEALTH_COMPONENT: Final[str] = "backup"
ERROR_TEXT_CHARS: Final[int] = 500

StoreOpener = Callable[[], tuple[ChClient, str]]
"""Returns a writer client and the database to back up."""


@dataclass
class TaskState:
    """When a task last succeeded and when it was last attempted."""

    last_success: datetime | None = None
    last_attempt: datetime | None = None


@dataclass
class ScheduleState:
    """The persisted schedule: one :class:`TaskState` per task."""

    tasks: dict[str, TaskState] = field(default_factory=dict)

    def task(self, name: str) -> TaskState:
        """Return the state of ``name``, creating an empty one."""
        return self.tasks.setdefault(name, TaskState())


@dataclass(frozen=True)
class RunOutcome:
    """One scheduled run: what ran, whether it worked, and its figures."""

    task: str
    status: str
    value: float | None
    unit: str
    duration_seconds: float
    detail: dict[str, Any]
    observed_at: datetime


def _slot(task: str, moment: datetime) -> tuple[int, int]:
    """Return the comparable slot of ``moment``: ISO week or UTC day."""
    utc = moment.astimezone(UTC)
    if task == TASK_WEEKLY:
        iso = utc.isocalendar()
        return (iso.year, iso.week)
    return (utc.toordinal(), 0)


def is_due(
    task: str, now: datetime, state: TaskState, retry_after: timedelta = RETRY_AFTER
) -> bool:
    """Return whether ``task`` should run at ``now``.

    Due when its slot (ISO week for ``weekly``, UTC day for
    ``archive_daily``) is later than the slot of its last success, and any
    failed attempt since that success is at least ``retry_after`` old. A
    clock that went backwards never makes a task due again.
    """
    if state.last_success is not None:
        if _slot(task, state.last_success) >= _slot(task, now):
            return False
    failed = state.last_attempt is not None and (
        state.last_success is None or state.last_attempt > state.last_success
    )
    if failed and state.last_attempt is not None:
        return now - state.last_attempt >= retry_after
    return True


def due_tasks(
    now: datetime, state: ScheduleState, retry_after: timedelta = RETRY_AFTER
) -> list[str]:
    """Return the tasks due at ``now``, weekly first (a pure function)."""
    return [
        task
        for task in TASKS
        if is_due(task, now, state.tasks.get(task, TaskState()), retry_after)
    ]


def _when(value: object) -> datetime | None:
    """Parse a stored ISO time, or None."""
    if not isinstance(value, str) or not value:
        return None
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def load_state(path: Path) -> ScheduleState:
    """Read the schedule state; a missing file is an empty schedule.

    An unreadable file is logged as an error and treated as empty, so the
    worst case is one extra backup, never a skipped one.
    """
    if not path.is_file():
        return ScheduleState()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        tasks = {
            str(name): TaskState(
                last_success=_when(entry.get("last_success")),
                last_attempt=_when(entry.get("last_attempt")),
            )
            for name, entry in raw["tasks"].items()
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        LOG.error("backup schedule %s is unreadable (%s); starting afresh", path, exc)
        return ScheduleState()
    return ScheduleState(tasks=tasks)


def save_state(path: Path, state: ScheduleState) -> None:
    """Write the schedule state atomically."""
    payload = {
        "version": STATE_VERSION,
        "tasks": {
            name: {
                "last_success": (
                    entry.last_success.isoformat() if entry.last_success else None
                ),
                "last_attempt": (
                    entry.last_attempt.isoformat() if entry.last_attempt else None
                ),
            }
            for name, entry in sorted(state.tasks.items())
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _error_detail(exc: BaseException, seconds: float) -> dict[str, Any]:
    """Return the detail of a failed run."""
    return {"error": str(exc)[:ERROR_TEXT_CHARS], "duration_seconds": seconds}


@dataclass(frozen=True)
class BackupPlan:
    """Where the scheduled backups read from and write to."""

    backups_dir: Path
    audit_dir: Path
    keep: int


def _run_weekly(
    plan: BackupPlan,
    now: datetime,
    store: StoreOpener,
    clock: Callable[[], float],
) -> RunOutcome:
    """Run the weekly store backup and return its outcome."""
    started = clock()
    try:
        client, database = store()
        result = backup(
            client,
            database,
            plan.backups_dir,
            audit_dir=plan.audit_dir,
            keep=plan.keep,
            now=now,
        )
    except Exception as exc:  # pylint: disable=broad-exception-caught
        seconds = round(clock() - started, 3)
        LOG.error("weekly store backup failed: %s", exc)
        detail = _error_detail(exc, seconds)
        return RunOutcome(TASK_WEEKLY, "error", None, "rows", seconds, detail, now)
    seconds = round(clock() - started, 3)
    detail = {
        "backup": result.path.name,
        "tables": len(result.tables),
        "audit_files": result.audit_files,
        "pruned": len(result.pruned),
        "duration_seconds": seconds,
    }
    rows = float(sum(table.rows for table in result.tables))
    return RunOutcome(TASK_WEEKLY, "ok", rows, "rows", seconds, detail, now)


def _run_archive(
    plan: BackupPlan, now: datetime, clock: Callable[[], float]
) -> RunOutcome:
    """Run the standalone daily archive copy and return its outcome."""
    started = clock()
    try:
        result = archive_copy(plan.audit_dir, plan.backups_dir, keep=plan.keep, now=now)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        seconds = round(clock() - started, 3)
        LOG.error("daily archive copy failed: %s", exc)
        detail = _error_detail(exc, seconds)
        return RunOutcome(TASK_ARCHIVE, "error", None, "files", seconds, detail, now)
    seconds = round(clock() - started, 3)
    detail = {
        "archive": result.path.name,
        "pruned": len(result.pruned),
        "duration_seconds": seconds,
    }
    files = float(result.audit_files)
    return RunOutcome(TASK_ARCHIVE, "ok", files, "files", seconds, detail, now)


def _covered_by_weekly(weekly: RunOutcome) -> RunOutcome:
    """Return the archive outcome satisfied by a successful weekly backup."""
    detail = {
        "via": TASK_WEEKLY,
        "backup": weekly.detail.get("backup", ""),
        "duration_seconds": 0.0,
    }
    files = float(weekly.detail.get("audit_files", 0))
    when = weekly.observed_at
    return RunOutcome(TASK_ARCHIVE, "ok", files, "files", 0.0, detail, when)


def _record_all(
    outcomes: Sequence[RunOutcome], record: Callable[[RunOutcome], None]
) -> None:
    """Hand every outcome to ``record``; a failing recorder is logged only."""
    for outcome in outcomes:
        try:
            record(outcome)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            LOG.warning("could not record the %s backup run: %s", outcome.task, exc)


def run_due(  # pylint: disable=too-many-arguments
    now: datetime,
    plan: BackupPlan,
    *,
    store: StoreOpener,
    record: Callable[[RunOutcome], None],
    clock: Callable[[], float] = time.monotonic,
    retry_after: timedelta = RETRY_AFTER,
) -> list[RunOutcome]:
    """Run every task due at ``now``; persist the schedule; record each run."""
    state_path = plan.backups_dir / STATE_FILE
    state = load_state(state_path)
    due = due_tasks(now, state, retry_after)
    outcomes: list[RunOutcome] = []
    weekly: RunOutcome | None = None
    if TASK_WEEKLY in due:
        weekly = _run_weekly(plan, now, store, clock)
        outcomes.append(weekly)
    if TASK_ARCHIVE in due:
        if weekly is not None and weekly.status == "ok":
            outcomes.append(_covered_by_weekly(weekly))
        else:
            outcomes.append(_run_archive(plan, now, clock))
    for outcome in outcomes:
        entry = state.task(outcome.task)
        entry.last_attempt = now
        if outcome.status == "ok":
            entry.last_success = now
        save_state(state_path, state)
    _record_all(outcomes, record)
    return outcomes


def health_row(outcome: RunOutcome, stored_at: datetime) -> list[Any]:
    """Return a ``pipeline_health`` row (``PIPELINE_HEALTH_COLUMNS`` order)."""
    return [
        HEALTH_COMPONENT,
        outcome.task,
        outcome.status,
        outcome.value,
        outcome.unit,
        json.dumps(outcome.detail, sort_keys=True),
        outcome.observed_at,
        stored_at,
    ]


def insert_health(client: ChClient, outcome: RunOutcome) -> None:
    """Insert one backup run into ``pipeline_health`` of the bound database."""
    client.insert(
        "pipeline_health",
        [health_row(outcome, datetime.now(UTC))],
        column_names=list(PIPELINE_HEALTH_COLUMNS),
    )
