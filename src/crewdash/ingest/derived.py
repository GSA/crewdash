"""Derived tables ``sessions`` and ``runs_index``, rebuilt from stored rows.

Every batch the writer stores marks its keys dirty: ``ledger_events`` and
``run_records`` rows mark their ``run_key``, ``hook_events`` and
``transcript_meta`` rows their ``session_id``. Each refresh re-reads the
stored source rows of the dirty keys (raw tables are deduplicated on
``event_id`` here, the derived tables are read with ``FINAL``; transcript
lines, the bulk, are reduced to ``crewdash.ingest.transcript_facts`` by the
store), rebuilds their rows, and writes a new version only when it differs
from the stored one, so a
replay or a backfill over unchanged data adds no row. ``ReplacingMergeTree``
keeps the newest version by ``ingested_at``. The dirty keys live in memory, so
at start, and every ``RECONCILE_SECONDS`` after, two set queries also mark every
run and session whose source rows were stored after its derived row (or that
has none): derived state survives a restart.

``gate_wait_seconds`` pairs gates by the one rule of ``crewdash.common.gates``.

* ``runs_index``: one row per run, from ``ledger_events`` and the newest
  ``run_records`` snapshot. Status, stamps, and step facts come from run.json
  when the run has a record, otherwise from the ledger: ``running`` until a
  ``run_end`` line, then that line's ``detail.status`` when it is a run status
  (``complete`` when it carries none; a design default). Token, cost, and
  session counts sum the sessions attributed to the run.
* ``sessions``: one row per Claude Code session, from hook events, transcript
  metadata, and OTel log records (``otel_logs``, written by the collector).
  Attribution (``crewdash.ingest.attribution``) follows the Architecture
  identity order: the launch resource attributes (``crew.run.id`` with
  ``crew.workflow`` and ``crew.project`` when set), then any working folder
  the session reported under a run's project folder with the session window
  overlapping the run window, the run open at the session's last event
  winning between runs of one project; otherwise the session stays
  unattributed.

The ``otel_logs`` column names (``Timestamp``, ``LogAttributes``,
``ResourceAttributes``) follow the collector's ClickHouse exporter and are
unverified here (``contracts/fields.csv``); when the table is missing or
cannot be read, sessions are built from hooks and transcripts alone.

The static queries live in ``crewdash.ingest.derived_queries`` and the value
helpers in ``crewdash.ingest.derived_values``; this module imports them, so
every name it held before is still importable from here.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final, Protocol

from crewdash.common.gates import ledger_gate_lines, pair_gates, total_wait
from crewdash.ingest.attribution import OtelSummary, RunWindow, attribute
from crewdash.ingest.claims import Claim, ClaimsFolder
from crewdash.ingest.common import format_instant, parse_instant, utc_now
from crewdash.ingest.derived_queries import (
    HOOK_FIELDS,
    LEDGER_FIELDS,
    OTEL_FIELDS,
    Q_HOOKS,
    Q_LEDGER,
    Q_OTEL_EXISTS,
    Q_OTEL_RECENT,
    Q_OTEL_SESSIONS,
    Q_RECORDS,
    Q_RUN_WINDOWS,
    Q_RUNS_CURRENT,
    Q_SESSIONS_BY_RUN,
    Q_SESSIONS_CURRENT,
    Q_STALE_ACTIVE,
    Q_UNATTRIBUTED,
    Q_UNDERIVED_RUNS,
    Q_UNDERIVED_SESSIONS,
    RECORD_FIELDS,
    TOTAL_FIELDS,
    WINDOW_FIELDS,
)
from crewdash.ingest.derived_values import (
    EPOCH,
    _dedupe,
    _dict,
    _int,
    _latest,
    _param_time,
    _text,
    _when,
    as_utc,
)
from crewdash.ingest.ids import derive_workflow_key
from crewdash.ingest.schema import RUNS_INDEX_COLUMNS, SESSION_COLUMNS
from crewdash.ingest.sink import Batch, Row, StoreError, batch_token, param_chunks
from crewdash.ingest.transcript_facts import (
    TranscriptFacts,
    Usage,
    facts_from_rows,
    facts_from_store,
    main_model,
)

LOG = logging.getLogger(__name__)

SESSION_IDLE_SECONDS: Final[float] = 1800.0
"""Design default (unverified): a session with no event for 30 min is idle."""
DERIVE_SECONDS: Final[float] = 5.0
"""Design default: how often the service refreshes the derived tables."""
SCAN_SECONDS: Final[float] = 30.0
"""How often stale active sessions and new OTel sessions are looked for."""
RECONCILE_SECONDS: Final[float] = 300.0
"""Design default: how often runs and sessions without a current derived row are
looked for (the first look, at start, covers every stored source row)."""
OTEL_CHECK_SECONDS: Final[float] = 600.0
OTEL_LOOKBACK_SECONDS: Final[float] = 300.0
KEYS_PER_QUERY: Final[int] = 500
KEYS_PER_REFRESH: Final[int] = 2_000
CACHE_CAP: Final[int] = 200_000
RUN_STATUSES: Final[frozenset[str]] = frozenset(
    {"running", "complete", "blocked", "failed", "abandoned"}
)
LEDGER_END_STATUS: Final[str] = "complete"
"""Status of a run without a record after a run_end line with no status."""


class QueryStore(Protocol):  # pylint: disable=too-few-public-methods  # typing.Protocol
    """A store that also answers read queries."""

    def query(
        self, sql: str, parameters: Mapping[str, object]
    ) -> list[tuple[Any, ...]]:
        """Run a read query and return its rows."""


# --------------------------------------------------------------------------
# Row comparison (the other value helpers are in crewdash.ingest.derived_values)
# --------------------------------------------------------------------------


def _normalize(value: object) -> object:
    """Return a comparable form of a stored or computed value."""
    if isinstance(value, datetime):
        moment = as_utc(value)
        return format_instant(moment) if moment else None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, (list, tuple)):
        return [_normalize(item) for item in value]
    return value


def fingerprint(row: Mapping[str, object], columns: Sequence[str]) -> str:
    """Return the content of a derived row without its version column."""
    values = [_normalize(row.get(c)) for c in columns if c != "ingested_at"]
    return json.dumps(values, default=str, sort_keys=True)


# --------------------------------------------------------------------------
# runs_index
# --------------------------------------------------------------------------


@dataclass
class SessionTotals:
    """Sums over the sessions attributed to one run."""

    sessions: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    agents_launched: int = 0


@dataclass
class RunBase:
    """A runs_index row before the session sums, and its record's agent sum."""

    row: Row
    record_agents: int | None
    window: RunWindow


def _record_document(records: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Return the newest snapshot's document when it parses to an object."""
    if not records:
        return None
    newest = max(
        records, key=lambda r: (_when(r, "ingested_at"), _when(r, "ts_parsed"))
    )
    try:
        document = json.loads(_text(newest.get("document")))
    except ValueError:
        return None
    return document if isinstance(document, dict) else None


def _detail_status(row: Mapping[str, Any]) -> str:
    """Return a run_end line's ``detail.status`` when it is a run status."""
    try:
        detail = json.loads(_text(row.get("detail")) or "{}")
    except ValueError:
        return ""
    status = _dict(detail).get("status")
    return status if isinstance(status, str) and status in RUN_STATUSES else ""


def _gate_wait(lines: Sequence[Mapping[str, Any]]) -> float:
    """Sum the run's gate waits, paired by the one rule (``crewdash.common.gates``)."""
    return total_wait(pair_gates(ledger_gate_lines(lines)))


def _record_steps(document: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Return the step objects of a run record."""
    steps = (document or {}).get("steps")
    return [s for s in steps if isinstance(s, dict)] if isinstance(steps, list) else []


def derive_run_base(  # pylint: disable=too-many-locals
    run_key: str,
    ledger: Sequence[Mapping[str, Any]],
    records: Sequence[Mapping[str, Any]],
) -> RunBase | None:
    """Return a run's runs_index row without the attributed-session sums."""
    lines = sorted(_dedupe(ledger), key=lambda r: _int(r.get("line_no")))
    source = lines[0] if lines else (records[0] if records else None)
    if source is None:
        return None
    project, workflow = _text(source.get("project")), _text(source.get("workflow"))
    run_id = _text(source.get("run_id"))
    document = _record_document(records)
    run = _dict((document or {}).get("run"))
    flow = _dict(run.get("workflow"))
    steps = _record_steps(document)
    starts = [r for r in lines if r.get("event") == "run_start"]
    ends = [r for r in lines if r.get("event") == "run_end"]
    if document is not None and _text(run.get("status")):
        status = _text(run.get("status"))
    elif ends:
        status = _detail_status(ends[0]) or LEDGER_END_STATUS
    else:
        status = "running"
    started = _text(run.get("started")) if document is not None else ""
    if not started and starts:
        started = _text(starts[0].get("ts"))
    if document is not None:
        ended = run.get("ended") if isinstance(run.get("ended"), str) else None
    elif ends:
        ended = _text(ends[0].get("ts")) or None
    else:
        ended = None
    started_parsed = parse_instant(started)
    ended_parsed = parse_instant(ended) if ended else None
    declared = flow.get("steps_declared")
    steps_declared = (
        declared
        if isinstance(declared, int)
        and not isinstance(declared, bool)
        and declared >= 0
        else None
    )
    ledger_steps = {
        _text(r.get("step")) for r in lines if _text(r.get("step")).startswith("step-")
    }
    record_ids = {_text(s.get("id")) for s in steps if _text(s.get("id"))}
    if document is not None:
        steps_done = sum(1 for s in steps if s.get("status") == "done")
    else:
        steps_done = len(
            {_text(r.get("step")) for r in lines if r.get("event") == "step_end"}
            & ledger_steps
        )
    launched = [
        _dict(s.get("agents")).get("launched")
        for s in steps
        if isinstance(_dict(s.get("agents")).get("launched"), int)
    ]
    caps = [
        _int(_dict(s.get("agents")).get("cap"))
        for s in steps
        if isinstance(_dict(s.get("agents")).get("cap"), int)
    ]
    run_number = run.get("run_number")
    times = [t for t in (as_utc(r.get("ts_parsed")) for r in lines) if t is not None]
    row: Row = {
        "project": project,
        "workflow": workflow,
        "run_id": run_id,
        "run_key": run_key,
        "workflow_key": derive_workflow_key(project, workflow),
        "workflow_file": _text(flow.get("file")) or f"{workflow}.md",
        "workflow_title": _text(flow.get("title")) or workflow,
        "category": _text(flow.get("category")),
        "run_number": (
            run_number
            if isinstance(run_number, int) and 0 <= run_number < 2**32
            else None
        ),
        "status": status,
        "started": started,
        "started_parsed": started_parsed,
        "ended": ended,
        "ended_parsed": ended_parsed,
        "steps_declared": steps_declared,
        "steps_done": steps_done,
        "steps_total": max(steps_declared or 0, len(record_ids | ledger_steps)),
        "agents_launched": 0,
        "agents_cap": max(caps) if caps else None,
        "retries": sum(1 for r in lines if r.get("event") == "retry"),
        "errors": sum(1 for r in lines if r.get("event") == "error"),
        "gates_requested": sum(1 for r in lines if r.get("event") == "gate_requested"),
        "gate_wait_seconds": float(_gate_wait(lines)),
        "events_total": len(lines),
        "events_invalid": sum(1 for r in lines if not r.get("valid")),
        "sessions_attributed": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "last_event_at": max(times) if times else None,
        "has_run_record": int(bool(records)),
        "ingested_at": None,
    }
    window = RunWindow(project, workflow, run_id, run_key, started_parsed, ended_parsed)
    return RunBase(
        row=row,
        record_agents=sum(_int(v) for v in launched) if launched else None,
        window=window,
    )


def finish_run(base: RunBase, totals: SessionTotals) -> Row:
    """Return the complete runs_index row: base facts plus session sums."""
    row = dict(base.row)
    row["agents_launched"] = (
        base.record_agents if base.record_agents is not None else totals.agents_launched
    )
    row["sessions_attributed"] = totals.sessions
    row["input_tokens"] = totals.input_tokens
    row["output_tokens"] = totals.output_tokens
    row["cost_usd"] = float(totals.cost_usd)
    return row


# --------------------------------------------------------------------------
# sessions
# --------------------------------------------------------------------------


def declared_run(
    claims: Mapping[str, Claim],
    otel: OtelSummary | None,
    runs: Sequence[RunWindow],
) -> RunWindow | None:
    """Return the run a session declared, or None.

    The session's OTel resource carries its tag; the claim of that tag names
    the run. The derived run's window is used when the run has one already
    (``crewdash run open`` also wrote the ledger's ``run_start``, so it soon
    does); until then the claim's own open and close times stand in.
    """
    if otel is None or not otel.session_tag:
        return None
    claim = claims.get(otel.session_tag)
    if claim is None:
        return None
    for run in runs:
        if run.run_key == claim.run.run_key:
            return run
    return claim.run


def _named(hooks: Sequence[Mapping[str, Any]], name: str) -> list[Mapping[str, Any]]:
    """Return the hook rows of one event name."""
    return [h for h in hooks if h.get("hook_event_name") == name]


def derive_session(  # pylint: disable=too-many-arguments,too-many-locals
    session_id: str,
    hooks_in: Sequence[Mapping[str, Any]],
    transcripts_in: Sequence[Mapping[str, Any]] | TranscriptFacts,
    otel: OtelSummary | None,
    runs: Sequence[RunWindow],
    *,
    now: datetime,
    idle_seconds: float = SESSION_IDLE_SECONDS,
    declared: RunWindow | None = None,
) -> Row:
    """Return the sessions row of one session from its stored source rows.

    The transcript lines arrive reduced to their ``TranscriptFacts`` (the
    refresher has the store reduce them) or as rows (reduced here). ``now``
    decides between ``active`` and ``idle``: a session with no event for more
    than ``idle_seconds`` before it is idle. ``declared`` is the run the
    session's claim names (``declared_run``), which wins the attribution.
    """
    hooks = sorted(_dedupe(hooks_in), key=lambda r: (_when(r), str(r["event_id"])))
    facts = (
        transcripts_in
        if isinstance(transcripts_in, TranscriptFacts)
        else facts_from_rows(transcripts_in)
    )
    times = [t for t in (as_utc(h.get("ts_parsed")) for h in hooks) if t is not None]
    times.extend(t for t in facts.span if t is not None)
    if otel is not None:
        times.extend(t for t in (as_utc(otel.first_ts), as_utc(otel.last_ts)) if t)
    starts = [
        t
        for t in (as_utc(h.get("ts_parsed")) for h in _named(hooks, "SessionStart"))
        if t
    ]
    started_at = min(starts) if starts else (min(times) if times else None)
    last_event_at = max(times) if times else EPOCH
    ends = _named(hooks, "SessionEnd")
    ended_at: datetime | None = None
    end_reason = ""
    if ends:
        last_end = ends[-1]
        end_time = as_utc(last_end.get("ts_parsed"))
        if end_time is not None and not any(s > end_time for s in starts):
            ended_at, end_reason = end_time, _text(last_end.get("end_reason"))
    if ended_at is not None:
        state = "ended"
    elif (now - last_event_at).total_seconds() > idle_seconds:
        state = "idle"
    else:
        state = "active"
    seen_cwds = sorted(
        [
            (_when(h), str(h["event_id"]), _text(h.get("cwd")))
            for h in hooks
            if _text(h.get("cwd"))
        ]
        + list(facts.cwds)
    )
    cwds = list(dict.fromkeys(folder for _, _, folder in seen_cwds))
    cwd = cwds[0] if cwds else ""
    window = None
    if started_at is not None:
        window = (started_at, ended_at or last_event_at)
    attribution, run = attribute(otel, cwds, window, runs, declared)
    usage = facts.usage
    if not usage.seen and otel is not None and otel.api_requests:
        usage = Usage(
            otel.input_tokens, otel.output_tokens, otel.cache_read, otel.cache_creation
        )
    started_agents = {_text(h.get("agent_id")) for h in _named(hooks, "SubagentStart")}
    stopped_agents = {_text(h.get("agent_id")) for h in _named(hooks, "SubagentStop")}
    launched = {a for a in started_agents | facts.file_agents if a}
    sources = {"hook"} if hooks else set()
    if facts.rows:
        sources.add("transcript")
    if otel is not None:
        sources.add("otel")
    claude_version = facts.newest.claude_version or (
        otel.version if otel is not None else ""
    )
    return {
        "session_id": session_id,
        "project": run.project if run else "",
        "workflow": run.workflow if run else "",
        "run_id": run.run_id if run else "",
        "run_key": run.run_key if run else "",
        "attribution": attribution,
        "cwd": cwd,
        "git_branch": facts.newest.git_branch,
        "claude_version": claude_version,
        "main_model": main_model(facts, hooks),
        "permission_mode": _latest(hooks, "permission_mode"),
        "started_at": started_at,
        "ended_at": ended_at,
        "last_event_at": last_event_at,
        "state": state,
        "end_reason": end_reason,
        "agents_launched": len(launched),
        "agents_open": len({a for a in started_agents - stopped_agents if a}),
        "tool_calls": len(_named(hooks, "PreToolUse")),
        "tool_failures": len(_named(hooks, "PostToolUseFailure")),
        "permission_denials": len(_named(hooks, "PermissionDenied"))
        + (otel.rejects if otel is not None else 0),
        "api_errors": len(_named(hooks, "StopFailure"))
        + (otel.api_errors if otel is not None else 0),
        "input_tokens": usage.input_tokens + usage.cache_read + usage.cache_creation,
        "output_tokens": usage.output_tokens,
        "cache_read_tokens": usage.cache_read,
        "cache_creation_tokens": usage.cache_creation,
        "cost_usd": float(otel.cost_usd) if otel is not None else 0.0,
        "sources": sorted(sources),
        "ingested_at": None,
    }


# --------------------------------------------------------------------------
# The refresher
# --------------------------------------------------------------------------


@dataclass
class RefreshResult:
    """Batches to write and whether dirty keys remain for another refresh."""

    batches: list[Batch] = field(default_factory=list)
    more: bool = False
    failed: bool = False

    @property
    def rows(self) -> int:
        """Rows in the batches."""
        return sum(len(batch.rows) for batch in self.batches)


def _chunks(keys: Sequence[str]) -> Iterable[list[str]]:
    """Yield key lists small enough for one query (by count and encoded size)."""
    yield from param_chunks(keys, max_items=KEYS_PER_QUERY)


class DerivedTables:  # pylint: disable=too-many-instance-attributes
    """Track dirty keys from stored batches and rebuild their derived rows."""

    def __init__(
        self,
        store: QueryStore,
        *,
        clock: Callable[[], datetime] = utc_now,
        idle_seconds: float = SESSION_IDLE_SECONDS,
        claims_dir: Path | None = None,
        uploaded_claims_dir: Path | None = None,
    ) -> None:
        """Read through ``store``; ``clock`` gives the time used for ``state``.

        ``claims_dir`` is the data home's ``spool/claims`` folder (the runs
        sessions declared with ``crewdash run open``); None reads no claims.
        ``uploaded_claims_dir`` is ``spool/uploads/claims``, the claims client
        installs uploaded; a local claim wins over an uploaded one for a tag.
        """
        self._store = store
        self._clock = clock
        self._idle = idle_seconds
        self._claims = ClaimsFolder(claims_dir)
        self._uploaded_claims = ClaimsFolder(uploaded_claims_dir)
        self.dirty_runs: set[str] = set()
        self.dirty_sessions: set[str] = set()
        self._cache: dict[tuple[str, str], str] = {}
        self._otel_available: bool | None = None
        self._otel_checked: float = float("-inf")
        self._otel_cursor: datetime | None = None
        self._next_scan: float = float("-inf")
        self._next_reconcile: float = float("-inf")
        self._reconciled_at: datetime | None = None

    # ------------------------------------------------------------ tracking

    def observe(self, batch: Batch) -> None:
        """Mark the keys of a stored batch dirty (writer listener)."""
        if batch.table in ("ledger_events", "run_records"):
            self.dirty_runs.update(
                str(r["run_key"]) for r in batch.rows if r.get("run_key")
            )
        elif batch.table in ("hook_events", "transcript_meta"):
            self.dirty_sessions.update(
                str(r["session_id"]) for r in batch.rows if r.get("session_id")
            )

    # -------------------------------------------------------------- reads

    def _select(
        self, sql: str, fields: Sequence[str], keys: Sequence[str]
    ) -> list[dict[str, Any]]:
        """Run a keyed query in chunks and return rows as dicts."""
        rows: list[dict[str, Any]] = []
        for chunk in _chunks(sorted(keys)):
            for values in self._store.query(sql, {"keys": chunk}):
                rows.append(dict(zip(fields, values, strict=True)))
        return rows

    def _otel_ready(self, monotonic_now: float) -> bool:
        """Return True when ``otel_logs`` exists and can be read."""
        if monotonic_now - self._otel_checked >= OTEL_CHECK_SECONDS:
            self._otel_checked = monotonic_now
            try:
                rows = self._store.query(Q_OTEL_EXISTS, {})
                available = bool(rows and rows[0][0])
            except StoreError as exc:
                LOG.warning("cannot check otel_logs: %s", exc)
                available = False
            if available != self._otel_available:
                LOG.info("otel_logs %s", "found" if available else "not available")
            self._otel_available = available
        return bool(self._otel_available)

    def _otel_summaries(
        self, sessions: Sequence[str], monotonic_now: float
    ) -> dict[str, OtelSummary]:
        """Return OTel facts per session ({} when OTel cannot be read)."""
        if not sessions or not self._otel_ready(monotonic_now):
            return {}
        try:
            rows = self._select(Q_OTEL_SESSIONS, OTEL_FIELDS, sessions)
        except StoreError as exc:
            LOG.warning(
                "cannot read otel_logs; sessions use hooks and transcripts: %s", exc
            )
            self._otel_available = False
            return {}
        summaries: dict[str, OtelSummary] = {}
        for row in rows:
            summaries[str(row["session_id"])] = OtelSummary(
                api_errors=_int(row["api_errors"]),
                rejects=_int(row["rejects"]),
                api_requests=_int(row["api_requests"]),
                cost_usd=float(row["cost_usd"] or 0.0),
                input_tokens=_int(row["input_tokens"]),
                output_tokens=_int(row["output_tokens"]),
                cache_read=_int(row["cache_read"]),
                cache_creation=_int(row["cache_creation"]),
                version=_text(row["version"]),
                run_id=_text(row["run_id"]),
                workflow=_text(row["workflow"]),
                project=_text(row["project"]),
                session_tag=_text(row["session_tag"]),
                first_ts=as_utc(row["first_ts"]),
                last_ts=as_utc(row["last_ts"]),
            )
        return summaries

    def _scan(self, monotonic_now: float) -> None:
        """Mark stale active sessions and sessions with new OTel records dirty."""
        if monotonic_now < self._next_scan:
            return
        self._next_scan = monotonic_now + SCAN_SECONDS
        now = self._clock()
        cutoff = now - timedelta(seconds=self._idle)
        for (session_id,) in self._store.query(
            Q_STALE_ACTIVE, {"cutoff": _param_time(cutoff)}
        ):
            self.dirty_sessions.add(str(session_id))
        if not self._otel_ready(monotonic_now):
            return
        since = self._otel_cursor or EPOCH
        try:
            rows = self._store.query(Q_OTEL_RECENT, {"since": _param_time(since)})
        except StoreError as exc:
            LOG.warning("cannot scan otel_logs: %s", exc)
            return
        self.dirty_sessions.update(str(row[0]) for row in rows if row[0])
        self._otel_cursor = now - timedelta(seconds=OTEL_LOOKBACK_SECONDS)

    def _reconcile(self, monotonic_now: float) -> None:
        """Mark runs and sessions whose derived row is missing or older than a source.

        The dirty sets live in memory, so source rows stored before a restart
        but never derived are found here: at start over every stored source row,
        then every ``RECONCILE_SECONDS`` over the rows stored since the previous
        look (with one interval of overlap). Two set queries, no per-key scan.
        """
        if monotonic_now < self._next_reconcile:
            return
        started = self._clock()
        if self._reconciled_at is None:
            since = EPOCH
        else:
            since = self._reconciled_at - timedelta(seconds=RECONCILE_SECONDS)
        params = {"since": _param_time(since)}
        runs = {str(row[0]) for row in self._store.query(Q_UNDERIVED_RUNS, params)}
        sessions = {
            str(row[0]) for row in self._store.query(Q_UNDERIVED_SESSIONS, params)
        }
        runs.discard("")
        sessions.discard("")
        self.dirty_runs.update(runs)
        self.dirty_sessions.update(sessions)
        self._reconciled_at = started
        self._next_reconcile = monotonic_now + RECONCILE_SECONDS
        if runs or sessions:
            LOG.info(
                "re-deriving %d run(s) and %d session(s) whose derived rows are "
                "missing or older than their sources",
                len(runs),
                len(sessions),
            )

    # ------------------------------------------------------------- refresh

    def refresh(self, monotonic_now: float) -> RefreshResult:
        """Rebuild the derived rows of the dirty keys; return what changed.

        A store failure puts the keys back as dirty and is raised.
        """
        self._reconcile(monotonic_now)
        self._scan(monotonic_now)
        runs = sorted(self.dirty_runs)[:KEYS_PER_REFRESH]
        sessions = sorted(self.dirty_sessions)[:KEYS_PER_REFRESH]
        self.dirty_runs.difference_update(runs)
        self.dirty_sessions.difference_update(sessions)
        if not runs and not sessions:
            return RefreshResult()
        try:
            result = self._rebuild(set(runs), set(sessions), monotonic_now)
        except StoreError:
            self.dirty_runs.update(runs)
            self.dirty_sessions.update(sessions)
            raise
        result.more = bool(self.dirty_runs or self.dirty_sessions)
        return result

    def _bases(self, run_keys: set[str]) -> dict[str, RunBase]:
        """Return the base facts of runs from their ledger lines and records."""
        if not run_keys:
            return {}
        ledger: dict[str, list[dict[str, Any]]] = {}
        for row in self._select(Q_LEDGER, LEDGER_FIELDS, list(run_keys)):
            ledger.setdefault(str(row["run_key"]), []).append(row)
        records: dict[str, list[dict[str, Any]]] = {}
        for row in self._select(Q_RECORDS, RECORD_FIELDS, list(run_keys)):
            records.setdefault(str(row["run_key"]), []).append(row)
        bases: dict[str, RunBase] = {}
        for key in run_keys:
            base = derive_run_base(key, ledger.get(key, []), records.get(key, []))
            if base is not None:
                bases[key] = base
        return bases

    def _windows(self, bases: Mapping[str, RunBase]) -> list[RunWindow]:
        """Return every run's window, with freshly rebuilt runs taking priority."""
        windows: dict[str, RunWindow] = {}
        for values in self._store.query(Q_RUN_WINDOWS, {}):
            row = dict(zip(WINDOW_FIELDS, values, strict=True))
            windows[str(row["run_key"])] = RunWindow(
                _text(row["project"]),
                _text(row["workflow"]),
                _text(row["run_id"]),
                str(row["run_key"]),
                as_utc(row["started_parsed"]),
                as_utc(row["ended_parsed"]),
            )
        for key, base in bases.items():
            windows[key] = base.window
        return list(windows.values())

    def _current(
        self, sql: str, columns: Sequence[str], key: str, keys: Iterable[str]
    ) -> dict[str, dict[str, Any]]:
        """Return the stored (FINAL) rows of a derived table by key."""
        fields = [c for c in columns if c != "ingested_at"]
        rows = self._select(sql, fields, list(keys))
        return {str(row[key]): row for row in rows}

    def _changed(
        self,
        table: str,
        key_column: str,
        rows: Sequence[Row],
        current: Mapping[str, Mapping[str, Any]],
    ) -> list[tuple[Row, str]]:
        """Return the rows whose content differs from the stored version."""
        columns = SESSION_COLUMNS if table == "sessions" else RUNS_INDEX_COLUMNS
        changed: list[tuple[Row, str]] = []
        for row in rows:
            key = str(row[key_column])
            new = fingerprint(row, columns)
            old = self._cache.get((table, key))
            if old is None and key in current:
                old = fingerprint(current[key], columns)
                self._remember(table, key, old)
            if new != old:
                changed.append((row, new))
        return changed

    def _remember(self, table: str, key: str, value: str) -> None:
        """Cache a key's stored fingerprint (bounded)."""
        self._cache[(table, key)] = value
        while len(self._cache) > CACHE_CAP:
            del self._cache[next(iter(self._cache))]

    def _batch(
        self, table: str, key_column: str, changed: list[tuple[Row, str]]
    ) -> Batch:
        """Return a batch whose commit records the new fingerprints."""
        rows = [row for row, _ in changed]
        prints = [(str(row[key_column]), value) for row, value in changed]

        def commit() -> None:
            for key, value in prints:
                self._remember(table, key, value)

        return Batch(
            table=table,
            rows=rows,
            token=batch_token(table, *(value for _, value in prints)),
            on_commit=commit,
            dedupe=False,
        )

    def _rebuild(  # pylint: disable=too-many-locals
        self, runs: set[str], sessions: set[str], monotonic_now: float
    ) -> RefreshResult:
        """Rebuild sessions first (they need run windows), then runs."""
        bases = self._bases(runs)
        windows = self._windows(bases)
        starts = [b.window.started for b in bases.values() if b.window.started]
        if starts:
            for (session_id,) in self._store.query(
                Q_UNATTRIBUTED, {"since": _param_time(min(starts))}
            ):
                sessions.add(str(session_id))
        result = RefreshResult()
        affected = set(runs)
        new_sessions: dict[str, Row] = {}
        if sessions:
            keys = sorted(sessions)
            hooks: dict[str, list[dict[str, Any]]] = {}
            for row in self._select(Q_HOOKS, HOOK_FIELDS, keys):
                hooks.setdefault(str(row["session_id"]), []).append(row)
            transcripts = facts_from_store(self._select, keys)
            otel = self._otel_summaries(keys, monotonic_now)
            claims = (
                {**self._uploaded_claims.load(), **self._claims.load()} if otel else {}
            )
            now = self._clock()
            rows = [
                derive_session(
                    sid,
                    hooks.get(sid, []),
                    transcripts.get(sid, TranscriptFacts()),
                    otel.get(sid),
                    windows,
                    now=now,
                    idle_seconds=self._idle,
                    declared=declared_run(claims, otel.get(sid), windows),
                )
                for sid in keys
                if sid in hooks or sid in transcripts or sid in otel
            ]
            current = self._current(
                Q_SESSIONS_CURRENT, SESSION_COLUMNS, "session_id", keys
            )
            changed = self._changed("sessions", "session_id", rows, current)
            for row, _ in changed:
                new_sessions[str(row["session_id"])] = row
                affected.add(str(row["run_key"]))
                old = current.get(str(row["session_id"]))
                if old is not None:
                    affected.add(str(old["run_key"]))
            if changed:
                result.batches.append(self._batch("sessions", "session_id", changed))
        affected.discard("")
        if affected:
            missing = affected - set(bases)
            bases.update(self._bases(missing))
            totals = self._totals(affected, new_sessions)
            rows = [
                finish_run(bases[key], totals.get(key, SessionTotals()))
                for key in sorted(affected)
                if key in bases
            ]
            current = self._current(
                Q_RUNS_CURRENT, RUNS_INDEX_COLUMNS, "run_key", affected
            )
            changed = self._changed("runs_index", "run_key", rows, current)
            if changed:
                result.batches.append(self._batch("runs_index", "run_key", changed))
        return result

    def _totals(
        self, run_keys: set[str], new_sessions: Mapping[str, Row]
    ) -> dict[str, SessionTotals]:
        """Sum attributed sessions per run: stored versions overlaid with new ones."""
        per_session: dict[str, Mapping[str, Any]] = {
            str(row["session_id"]): row
            for row in self._select(Q_SESSIONS_BY_RUN, TOTAL_FIELDS, list(run_keys))
        }
        per_session.update(new_sessions)
        totals: dict[str, SessionTotals] = {}
        for row in per_session.values():
            key = str(row.get("run_key", ""))
            if key not in run_keys:
                continue
            total = totals.setdefault(key, SessionTotals())
            total.sessions += 1
            total.input_tokens += _int(row.get("input_tokens"))
            total.output_tokens += _int(row.get("output_tokens"))
            total.cost_usd += float(row.get("cost_usd") or 0.0)
            total.agents_launched += _int(row.get("agents_launched"))
        return totals
