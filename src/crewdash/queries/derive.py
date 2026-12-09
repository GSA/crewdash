"""Pure computations behind the query module: no database access here.

* ``pair_gates`` pairs gate_requested and gate_resolved ledger lines.
* ``merge_steps`` joins run.json ``steps[]`` with the ledger's per-step facts.
* ``critical_path``, ``union_seconds``, ``fan_out_peak``, and
  ``retry_amplification`` compute the run-efficiency figures.
* ``build_run_document`` builds a run.json-compatible document from ledger lines
  for a run that has no run record.
* ``make_cursor`` and ``parse_cursor`` encode the server-sent-event cursor.
* ``CanaryClock`` timestamps canaries on display for the screen lag.
"""

from __future__ import annotations

import json
import math
import re
import threading
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, cast

from crewdash.common import columns, gates
from crewdash.queries.timefmt import (
    UNKNOWN,
    iso,
    parse_stamp,
    seconds_between,
    to_utc,
)

if TYPE_CHECKING:
    from contracts.interfaces import HealthCheck, LedgerEvent, RunSummary, StepRow

RUN_STATUSES: Final[frozenset[str]] = frozenset(
    {"running", "complete", "blocked", "failed", "abandoned"}
)
STEP_STATUSES: Final[frozenset[str]] = frozenset(
    {"pending", "running", "blocked", "done", "failed", "skipped"}
)
LEDGER_EVENTS: Final[tuple[str, ...]] = columns.LEDGER_EVENT_NAMES
LEDGER_LEVELS: Final[frozenset[str]] = frozenset({"debug", "info", "warn", "error"})
STEP_ID: Final[re.Pattern[str]] = re.compile(r"^step-\d{2,}$")
CURSOR: Final[re.Pattern[str]] = re.compile(r"^(\d{13})-(\d+)$")
STAMP_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$"),
    re.compile(r"^\d{4}(-\d{2}(-\d{2})?)?$"),
)
_RUN_TO_STEP_STATUS: Final[Mapping[str, str]] = {
    "complete": "done",
    "failed": "failed",
    "blocked": "blocked",
    "abandoned": "failed",
}
RUN_DOCUMENT_SCHEMA_VERSION: Final[str] = "1.0.0"
RUN_DOCUMENT_MAX_EVENTS: Final[int] = 5000


# --------------------------------------------------------------------------
# Gates
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class GateInterval:
    """One gate wait: requested, and resolved when it closed."""

    step: str
    requested: datetime
    resolved: datetime | None

    @property
    def seconds(self) -> float | None:
        """Return the closed wait in seconds (kept when negative), or None if open."""
        if self.resolved is None:
            return None
        return (to_utc(self.resolved) - to_utc(self.requested)).total_seconds()


def detail_object(raw: object) -> dict[str, Any] | None:
    """Return a ledger ``detail`` as a dict, or None when absent or not an object."""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def detail_list(raw: object) -> list[Any] | None:
    """Return a JSON array cell as a list, or None when absent or not an array."""
    if isinstance(raw, list):
        return raw
    if not isinstance(raw, str) or not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, list) else None


def _gate_line(line: Mapping[str, Any]) -> gates.GateLine:
    """Return one ledger line (``ts`` a datetime or None) as a pairing input."""
    moment = line.get("ts")
    return gates.GateLine(
        event=str(line.get("event", "")),
        step=str(line.get("step", "")),
        label=gates.gate_label(line.get("detail")),
        ts=to_utc(moment) if isinstance(moment, datetime) else None,
    )


def pair_gates(lines: Iterable[Mapping[str, Any]]) -> list[GateInterval]:
    """Pair gate lines, given in line order, by the one rule (crewdash.common.gates).

    Each line holds ``step``, ``event``, ``ts`` (a datetime or None), and
    ``detail``. A ``gate_resolved`` closes the latest open request with the same
    ``detail.gate`` label in any step; an unlabeled one the latest open
    unlabeled request of its step. Every request with a known stamp gives an
    interval: open ones end in None. A pair whose resolve has no known stamp is
    closed but gives no interval, and a request without a stamp gives none.
    """
    waits = gates.pair_gates(
        _gate_line(line) for line in lines if line.get("event") in gates.GATE_EVENTS
    )
    intervals: list[GateInterval] = []
    for wait in waits:
        requested = wait.request.ts
        if requested is None:
            continue
        if wait.resolve is None:
            intervals.append(GateInterval(wait.step, requested, None))
        elif wait.resolve.ts is not None:
            intervals.append(GateInterval(wait.step, requested, wait.resolve.ts))
    return intervals


def gate_totals(intervals: Iterable[GateInterval]) -> dict[str, float]:
    """Return the sum of closed gate waits per step."""
    totals: dict[str, float] = {}
    for gate in intervals:
        seconds = gate.seconds
        if seconds is not None:
            totals[gate.step] = totals.get(gate.step, 0.0) + seconds
    return totals


# --------------------------------------------------------------------------
# Steps
# --------------------------------------------------------------------------


def _int_or_none(value: object) -> int | None:
    """Return an int for integer-like values, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _ordered_nodes(pairs: Iterable[Sequence[Any]]) -> list[str]:
    """Return distinct nodes in first-seen line order from (line_no, node) pairs."""
    seen: dict[str, int] = {}
    for line_no, node in pairs:
        name = str(node)
        if name and (name not in seen or int(line_no) < seen[name]):
            seen[name] = int(line_no)
    return [name for name, _ in sorted(seen.items(), key=lambda item: item[1])]


def _derived_status(ledger: Mapping[str, Any] | None, run_status: str) -> str:
    """Return the status of a step known only from the ledger."""
    if ledger and int(ledger.get("ends") or 0) > 0:
        return "done"
    if run_status == "running":
        return "running"
    return _RUN_TO_STEP_STATUS.get(run_status, "done")


def _ledger_status(
    status: str, item: Mapping[str, Any], facts: Mapping[str, Any] | None, run: str
) -> str:
    """Return a declared step's status, letting the ledger overrule a stale record.

    A run record is written at step boundaries, so between two snapshots it
    still says ``pending`` for a step whose ``step_start`` line is already in
    the ledger, or ``running`` for one whose ``step_end`` line is. A terminal
    record status (done, failed, skipped, blocked) is kept as written. A step
    the record restarted after the ledger's last ``step_end`` keeps its record
    status too.
    """
    if status not in ("pending", "running") or not facts:
        return status
    restarted = parse_stamp(_stamp_text(item.get("started")))
    last_end = parse_stamp(_stamp_text(facts.get("ended_l")))
    if restarted is not None and last_end is not None and restarted > last_end:
        return status
    if int(facts.get("ends") or 0) > 0:
        return "done"
    if facts.get("started_l") is not None:
        return _derived_status(facts, run)
    return status


def merge_steps(  # pylint: disable=too-many-locals
    run_key: str,
    declared: Sequence[Mapping[str, Any]] | None,
    ledger: Sequence[Mapping[str, Any]],
    gate_seconds: Mapping[str, float],
    run_status: str,
) -> list[StepRow]:
    """Join run.json ``steps[]`` with the ledger's per-step aggregates.

    ``declared`` is the newest run record's ``steps`` list (or None). ``ledger``
    holds one mapping per step id with ``step``, ``first_line``, ``started_l``,
    ``ended_l``, ``ends``, ``retries``, ``gates_requested``, ``batches``,
    ``events``, ``errors``, and ``node_pairs``. Declared steps come first in
    declared order; steps seen only in the ledger follow in first-seen order.
    """
    by_step = {str(row["step"]): row for row in ledger}
    rows: list[StepRow] = []
    seen: set[str] = set()
    for item in declared or ():
        if not isinstance(item, Mapping):
            continue
        step_id = item.get("id")
        if not isinstance(step_id, str) or step_id in seen:
            continue
        seen.add(step_id)
        facts = by_step.get(step_id)
        raw_agents = item.get("agents")
        agents: Mapping[str, Any] = raw_agents if isinstance(raw_agents, dict) else {}
        started = item.get("started") or (facts or {}).get("started_l")
        ended = item.get("ended") or (facts or {}).get("ended_l")
        retries = _int_or_none(item.get("retries"))
        batches = item.get("batches")
        status = item.get("status")
        status = status if status in STEP_STATUSES else "pending"
        rows.append(
            _step_row(
                run_key=run_key,
                step_id=step_id,
                position=len(rows) + 1,
                name=str(item.get("name") or step_id),
                status=_ledger_status(status, item, facts, run_status),
                declared=True,
                started=started,
                ended=ended,
                facts=facts,
                retries=retries,
                agents=agents,
                batches=len(batches) if isinstance(batches, list) else None,
                gate_wait=gate_seconds.get(step_id, 0.0),
            )
        )
    extra = sorted(
        (row for step, row in by_step.items() if step not in seen),
        key=lambda row: int(row.get("first_line") or 0),
    )
    for facts in extra:
        step_id = str(facts["step"])
        rows.append(
            _step_row(
                run_key=run_key,
                step_id=step_id,
                position=len(rows) + 1,
                name=step_id,
                status=_derived_status(facts, run_status),
                declared=False,
                started=facts.get("started_l"),
                ended=facts.get("ended_l"),
                facts=facts,
                retries=None,
                agents={},
                batches=None,
                gate_wait=gate_seconds.get(step_id, 0.0),
            )
        )
    return rows


def _step_row(  # pylint: disable=too-many-arguments
    *,
    run_key: str,
    step_id: str,
    position: int,
    name: str,
    status: str,
    declared: bool,
    started: object,
    ended: object,
    facts: Mapping[str, Any] | None,
    retries: int | None,
    agents: Mapping[str, Any],
    batches: int | None,
    gate_wait: float,
) -> StepRow:
    """Build one StepRow from declared and ledger facts."""
    facts = facts or {}
    started_text = _stamp_text(started)
    ended_text = _stamp_text(ended)
    return cast(
        "StepRow",
        {
            "run_key": run_key,
            "step_id": step_id,
            "position": position,
            "name": name,
            "status": status,
            "declared": declared,
            "started": started_text,
            "ended": ended_text,
            "duration_seconds": seconds_between(
                parse_stamp(started_text), parse_stamp(ended_text)
            ),
            "nodes": _ordered_nodes(facts.get("node_pairs") or ()),
            "retries": (
                retries if retries is not None else int(facts.get("retries") or 0)
            ),
            "agents_launched": _int_or_none(agents.get("launched")),
            "agents_cap": _int_or_none(agents.get("cap")),
            "agents_model": (
                agents.get("model") if isinstance(agents.get("model"), str) else None
            ),
            "batches": (
                batches if batches is not None else int(facts.get("batches") or 0)
            ),
            "gates_requested": int(facts.get("gates_requested") or 0),
            "gate_wait_seconds": float(gate_wait),
            "events": int(facts.get("events") or 0),
            "errors": int(facts.get("errors") or 0),
        },
    )


def _stamp_text(value: object) -> str | None:
    """Return a stamp as text: strings as written, datetimes as ISO Z."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return iso(value)
    text = str(value)
    return text or None


# --------------------------------------------------------------------------
# Efficiency
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Timed:
    """A step with a known start and end, in declared order."""

    step_id: str
    start: datetime
    end: datetime

    @property
    def seconds(self) -> float:
        """Return the duration in seconds."""
        return max(0.0, (self.end - self.start).total_seconds())


def clip_timed(steps: Iterable[Timed], lower: datetime, upper: datetime) -> list[Timed]:
    """Clip timed steps to the run window [lower, upper]; drop steps outside it.

    A run record can carry a step stamp from an earlier attempt of the same
    run id, before this run's ``run_start``; such time is not part of the run.
    """
    clipped = (
        Timed(step.step_id, max(step.start, lower), min(step.end, upper))
        for step in steps
    )
    return [step for step in clipped if step.end > step.start]


def critical_path(steps: Sequence[Timed]) -> tuple[float | None, list[str]]:
    """Return the longest dependent chain of step durations in declared order.

    Step B depends on an earlier-declared step A when A ended no later than B
    started; overlapping steps run in parallel. The chain with the largest sum
    of durations is the critical path. Returns (None, []) without timed steps.
    """
    if not steps:
        return None, []
    best: list[float] = []
    previous: list[int | None] = []
    for index, step in enumerate(steps):
        candidates = [(best[j], j) for j in range(index) if steps[j].end <= step.start]
        top = max(candidates, default=(0.0, None))
        best.append(top[0] + step.seconds)
        previous.append(top[1])
    top_index = max(range(len(steps)), key=lambda i: (best[i], -i))
    total = best[top_index]
    cursor: int | None = top_index
    chain: list[str] = []
    while cursor is not None:
        chain.append(steps[cursor].step_id)
        cursor = previous[cursor]
    return total, list(reversed(chain))


Interval = tuple[datetime, datetime]


def merge_intervals(intervals: Iterable[Interval]) -> list[Interval]:
    """Return the union of intervals as sorted, disjoint intervals."""
    merged: list[Interval] = []
    for start, end in sorted(item for item in intervals if item[1] > item[0]):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def clip_intervals(
    intervals: Iterable[Interval], lower: datetime, upper: datetime
) -> list[Interval]:
    """Clip intervals to [lower, upper] and drop empty ones."""
    clipped = ((max(start, lower), min(end, upper)) for start, end in intervals)
    return [item for item in clipped if item[1] > item[0]]


# --------------------------------------------------------------------------
# Pipeline health
# --------------------------------------------------------------------------

STALE_AFTER_SECONDS: Final[float] = 600.0
"""A periodic check older than this is stale: its component stopped reporting."""
PERIODIC_COMPONENTS: Final[tuple[str, ...]] = ("canary", "ingest.", "detect.")
"""Components that report every few seconds or minutes (prefix match); backups,
seals, and the self-check run on their own schedule and never go stale."""


def mark_stale(checks: Iterable[HealthCheck], now: datetime) -> list[HealthCheck]:
    """Return the checks with every stale periodic reading turned into ``warn``.

    The newest reading of a heartbeat, the canary, or a detection tier says
    ``ok`` forever once its component stops; a reading older than
    ``STALE_AFTER_SECONDS`` is reported as ``warn`` with ``stale_seconds`` in
    its detail, so the pipeline status and the services graph show the outage.
    """
    marked: list[HealthCheck] = []
    for check in checks:
        observed = parse_stamp(check["observed_at"])
        periodic = check["component"].startswith(PERIODIC_COMPONENTS)
        if observed is None or not periodic:
            marked.append(check)
            continue
        age = (now - observed).total_seconds()
        if age <= STALE_AFTER_SECONDS:
            marked.append(check)
            continue
        detail = dict(check["detail"])
        detail["stale_seconds"] = int(age)
        stale = {**check, "status": "warn", "detail": detail}
        marked.append(cast("HealthCheck", stale))
    return marked


def subtract_intervals(
    base: Sequence[Interval], cut: Sequence[Interval]
) -> list[Interval]:
    """Return ``base`` minus ``cut``; both are unions (sorted, disjoint)."""
    result: list[Interval] = []
    for start, end in base:
        pieces = [(start, end)]
        for cut_start, cut_end in cut:
            next_pieces: list[Interval] = []
            for piece_start, piece_end in pieces:
                if cut_end <= piece_start or cut_start >= piece_end:
                    next_pieces.append((piece_start, piece_end))
                    continue
                if cut_start > piece_start:
                    next_pieces.append((piece_start, cut_start))
                if cut_end < piece_end:
                    next_pieces.append((cut_end, piece_end))
            pieces = next_pieces
        result.extend(pieces)
    return result


def total_seconds(intervals: Iterable[Interval]) -> float:
    """Return the summed length of intervals in seconds."""
    return sum((end - start).total_seconds() for start, end in intervals)


def fan_out_peak(events: Iterable[tuple[datetime, str, str, str]]) -> int:
    """Return the most sub-agents open at once.

    ``events`` holds (time, hook_event_name, session_id, agent_id) for
    SubagentStart and SubagentStop. At equal times a stop is applied first.
    """
    ordered = sorted(events, key=lambda item: (item[0], item[1] != "SubagentStop"))
    open_agents: set[tuple[str, str]] = set()
    peak = 0
    for _, name, session_id, agent_id in ordered:
        key = (session_id, agent_id)
        if name == "SubagentStart":
            open_agents.add(key)
            peak = max(peak, len(open_agents))
        elif name == "SubagentStop":
            open_agents.discard(key)
    return peak


def retry_amplification(attempts: int, distinct_items: int) -> float | None:
    """Return attempts per distinct item, or None without items."""
    if distinct_items <= 0:
        return None
    return attempts / distinct_items


# --------------------------------------------------------------------------
# run.json-compatible document from the ledger
# --------------------------------------------------------------------------


def _is_stamp(value: object) -> bool:
    """Return True when ``value`` is a run.schema.json stamp."""
    if not isinstance(value, str):
        return False
    return value == UNKNOWN or any(p.match(value) for p in STAMP_PATTERNS)


def _stamp_or_none(value: object) -> str | None:
    """Return a schema-valid stamp or None."""
    if value is None:
        return None
    if _is_stamp(value):
        return cast(str, value)
    parsed = parse_stamp(value)
    return iso(parsed) if parsed is not None else None


def _document_step(row: StepRow) -> dict[str, Any]:
    """Return one run.json ``steps[]`` entry for a StepRow."""
    match = re.search(r"(\d+)$", row["step_id"])
    entry: dict[str, Any] = {
        "id": row["step_id"],
        "number": int(match.group(1)) if match else None,
        "name": row["name"],
        "status": row["status"] if row["status"] in STEP_STATUSES else "pending",
        "started": _stamp_or_none(row["started"]),
        "ended": _stamp_or_none(row["ended"]),
        "retries": row["retries"],
    }
    if row["agents_launched"] is not None or row["agents_cap"] is not None:
        entry["agents"] = {
            "launched": row["agents_launched"],
            "cap": row["agents_cap"],
            "model": row["agents_model"],
        }
    return entry


def _document_event(event: LedgerEvent) -> dict[str, Any] | None:
    """Return one run.json ``events[]`` entry, or None when the line cannot fit."""
    if not event["valid"]:
        return None
    if event["event"] not in LEDGER_EVENTS or event["level"] not in LEDGER_LEVELS:
        return None
    if not _is_stamp(event["ts"]):
        return None
    entry: dict[str, Any] = {
        "ts": event["ts"],
        "level": event["level"],
        "step": event["step"],
        "event": event["event"],
        "message": event["message"],
    }
    if event["detail"] is not None:
        entry["detail"] = event["detail"]
    return entry


def build_run_document(
    run: RunSummary, steps: Sequence[StepRow], events: Sequence[LedgerEvent]
) -> dict[str, Any]:
    """Build a run.json-compatible document from a run's ledger.

    Used when a run has no run record. Only valid ledger lines go into
    ``events`` (the newest ``RUN_DOCUMENT_MAX_EVENTS``), so the document
    validates against contracts/upstream/run.schema.json.
    """
    status = run["status"]
    if status not in RUN_STATUSES:
        status = "running" if run["ended"] is None else "complete"
    started = _stamp_or_none(run["started"]) or UNKNOWN
    document_events = [
        entry for entry in (_document_event(event) for event in events) if entry
    ][-RUN_DOCUMENT_MAX_EVENTS:]
    counts = {name: 0 for name in LEDGER_EVENTS}
    for entry in document_events:
        counts[entry["event"]] += 1
    run_number = run["run_number"]
    return {
        "schema_version": RUN_DOCUMENT_SCHEMA_VERSION,
        "run": {
            "run_id": run["run_id"],
            "run_number": run_number if run_number and run_number >= 1 else None,
            "workflow": {
                "file": run["workflow_file"] or f"{run['workflow']}.md",
                "title": run["workflow_title"] or run["workflow"],
                "category": run["category"] or None,
                "steps_declared": run["steps_declared"],
            },
            "status": status,
            "started": started,
            "ended": _stamp_or_none(run["ended"]),
        },
        "steps": [
            _document_step(row) for row in steps if STEP_ID.match(row["step_id"])
        ],
        "breakdowns": [
            {
                "key": "events_by_type",
                "label": "Ledger events by type",
                "scale": "nominal",
                "unit": "events",
                "items": [
                    {"label": name, "value": counts[name]} for name in LEDGER_EVENTS
                ],
            }
        ],
        "events": document_events,
    }


# --------------------------------------------------------------------------
# Stream cursor and canary clock
# --------------------------------------------------------------------------


def make_cursor(epoch_millis: int, sequence: int) -> str:
    """Return the stream cursor ``<13-digit epoch ms>-<sequence>``."""
    return f"{epoch_millis:013d}-{sequence}"


def parse_cursor(value: str) -> tuple[int, int]:
    """Parse a stream cursor; raise ValueError when it is malformed."""
    match = CURSOR.match(value)
    if not match:
        raise ValueError("invalid stream cursor")
    return int(match.group(1)), int(match.group(2))


def percentile(values: Sequence[float], fraction: float) -> float | None:
    """Return the nearest-rank percentile of ``values`` (None when empty)."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[rank - 1]


class CanaryClock:
    """Records when each canary was first displayed by this process.

    The ingest container writes a canary every 60 s; the API records the first
    time it serves each one, so the screen lag of a canary is the first display
    time minus the time it was written.
    """

    def __init__(self, max_entries: int = 512) -> None:
        """Create an empty clock that keeps the newest ``max_entries`` canaries."""
        self._lock = threading.Lock()
        self._lags: dict[datetime, float] = {}
        self._order: deque[datetime] = deque()
        self._max = max_entries

    def record(self, written_at: datetime, displayed_at: datetime) -> float:
        """Record a display and return that canary's first-display lag in seconds."""
        written = to_utc(written_at)
        with self._lock:
            if written not in self._lags:
                lag = max(0.0, (to_utc(displayed_at) - written).total_seconds())
                self._lags[written] = lag
                self._order.append(written)
                while len(self._order) > self._max:
                    self._lags.pop(self._order.popleft(), None)
            return self._lags[written]

    def p95(
        self, now: datetime, window: timedelta = timedelta(minutes=30)
    ) -> float | None:
        """Return the p95 first-display lag of canaries written within ``window``."""
        floor = to_utc(now) - window
        with self._lock:
            lags = [lag for written, lag in self._lags.items() if written >= floor]
        return percentile(lags, 0.95)
