# pylint: disable=too-many-lines
"""``ClickHouseQueries``: the one query module the API and the UI share.

It implements the ``Queries`` and ``AckWriter`` Protocols of
contracts/interfaces.py. Every statement lives in ``crewdash.queries.sql`` and
receives its values as server-side parameters. Reads go through the reader
client (``Settings.store.reader_user``); the acknowledge write goes through the
ack client (``Settings.store.ack_user``).
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, cast

from crewdash.common import columns
from crewdash.queries import derive, sql
from crewdash.queries.client import StoreUnavailable, connection_errors, lazy_client
from crewdash.queries.timefmt import (
    EPOCH,
    epoch_ms,
    iso,
    iso_required,
    parse_query_time,
    parse_stamp,
    seconds_between,
    to_utc,
    utcnow,
)

if TYPE_CHECKING:
    from contracts.interfaces import (
        AgentLink,
        CanaryLag,
        CatalogRule,
        Detection,
        DetectionSummary,
        Efficiency,
        GroupTotals,
        HealthCheck,
        LedgerEvent,
        Overview,
        PipelineHealth,
        RunDocument,
        RunSummary,
        SessionSummary,
        Stats,
        StepRow,
        StepTimeline,
        StreamEvent,
        StreamType,
        TimelineItem,
        ToolCall,
        Totals,
        WorkflowDetail,
        WorkflowSummary,
    )
    from crewdash.config import Settings

LOG = logging.getLogger(__name__)

SEVERITY_ID: Final[Mapping[str, int]] = {"info": 1, "low": 2, "medium": 3, "high": 4}
"""API severity to ``detections.severity_id`` (contracts/interfaces.SEVERITY_ID)."""

TOTAL_KEYS: Final[tuple[str, ...]] = (
    "runs_started",
    "runs_ended",
    "steps_done",
    "sessions_started",
    "agents_launched",
    *columns.TOOL_OUTCOME_COLUMNS,
    "api_requests",
    "api_errors",
    "errors",
    "retries",
    "gates_requested",
    "gate_wait_seconds",
    *columns.TOKEN_COLUMNS,
    "cost_usd",
    "active_seconds",
)
SESSION_TEXT_KEYS: Final[tuple[str, ...]] = (
    *columns.SESSION_TEXT_COLUMNS,
    "state",
    "end_reason",
)
"""SessionSummary keys read as text, in the order the summary lists them."""
FLOAT_TOTALS: Final[frozenset[str]] = frozenset(
    {"gate_wait_seconds", "cost_usd", "active_seconds"}
)
STREAM_TYPES: Final[tuple[str, ...]] = (
    "detection",
    "run",
    "session",
    "health",
    "canary",
)
STREAM_SQL: Final[Mapping[str, str]] = {
    "detection": sql.STREAM_DETECTIONS,
    "run": sql.STREAM_RUNS,
    "session": sql.STREAM_SESSIONS,
    "health": sql.STREAM_HEALTH,
    "canary": sql.STREAM_CANARY,
}
CANARY_TARGET_SECONDS: Final[float] = 15.0
STATS_DEFAULT_DAYS: Final[int] = 30
STREAM_REPLAY: Final[timedelta] = timedelta(minutes=5)
RECENT_RUNS: Final[int] = 20
TREND_RUNS: Final[int] = 100
OVERVIEW_LIMIT: Final[int] = 200
HEALTH_RANK: Final[Mapping[str, int]] = {"ok": 0, "unknown": 1, "warn": 2, "error": 3}
SEVERITY_WORDS: Final[tuple[str, ...]] = ("high", "medium", "low", "info")
"""The API's severity words, most severe first (the summary lists them all)."""
SEVERITY_BY_ID: Final[Mapping[int, str]] = {
    1: "info",
    2: "low",
    3: "medium",
    4: "high",
    5: "high",
    6: "high",
}
"""OCSF ``severity_id`` to the API's severity word (Critical and Fatal are high)."""
SESSION_BAR_STATUS: Final[Mapping[str, str]] = {"ended": "done", "active": "running"}
"""A session's timeline-bar status by its state; an idle session stays ``idle``."""
CLOSING_TOOL_EVENTS: Final[frozenset[str]] = frozenset(
    {"PostToolUse", "PostToolUseFailure", "PermissionDenied"}
)


def _int(value: object) -> int:
    """Return an int for a numeric cell (None and NaN become 0)."""
    if value is None or isinstance(value, bool):
        return int(bool(value))
    if isinstance(value, float) and math.isnan(value):
        return 0
    return int(cast(float, value))


def _float(value: object) -> float:
    """Return a float for a numeric cell (None and NaN become 0.0)."""
    if value is None:
        return 0.0
    number = float(cast(float, value))
    return 0.0 if math.isnan(number) else number


def _opt_int(value: object) -> int | None:
    """Return an int, or None for a NULL cell."""
    return None if value is None else _int(value)


def _opt_float(value: object) -> float | None:
    """Return a float, or None for a NULL or NaN cell."""
    if value is None:
        return None
    number = float(cast(float, value))
    return None if math.isnan(number) else number


def _text(value: object) -> str:
    """Return a cell as text ('' for NULL)."""
    return "" if value is None else str(value)


def _when(value: object) -> str | None:
    """Return a DateTime cell as ISO 8601 with Z, or None for NULL."""
    if isinstance(value, datetime):
        return iso(value)
    return None


def _json_object(value: object) -> dict[str, Any]:
    """Return a JSON-object cell as a dict ({} when absent or not an object)."""
    parsed = derive.detail_object(value)
    return parsed if parsed is not None else {}


def _strings(value: object) -> list[str]:
    """Return an Array(String) cell as a list of str."""
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value]


def _quantiles(values: object) -> tuple[float | None, float | None]:
    """Return (p50, p95) from a quantilesExact array cell."""
    if not isinstance(values, (list, tuple)) or len(values) < 2:
        return None, None
    return _opt_float(values[0]), _opt_float(values[1])


def _timed_steps(steps: Sequence[StepRow]) -> list[derive.Timed]:
    """Return the steps with a start and an end not before it, in step order."""
    return [
        derive.Timed(row["step_id"], start, end)
        for row in steps
        if (start := parse_stamp(row["started"])) is not None
        and (end := parse_stamp(row["ended"])) is not None
        and end >= start
    ]


def _busy_intervals(
    steps: Sequence[StepRow], sessions: Sequence[SessionSummary], run_end: datetime
) -> list[derive.Interval]:
    """Return when a step ran (open steps until ``run_end``) or a session was open."""
    busy: list[derive.Interval] = []
    for row in steps:
        start = parse_stamp(row["started"])
        if start is not None:
            busy.append((start, parse_stamp(row["ended"]) or run_end))
    for session in sessions:
        start = parse_stamp(session["started_at"])
        end = parse_stamp(session["ended_at"]) or parse_stamp(session["last_event_at"])
        if start is not None and end is not None:
            busy.append((start, end))
    return busy


def _active_seconds(
    busy: Sequence[derive.Interval],
    gates: Sequence[derive.Interval],
    run_start: datetime,
    run_end: datetime,
) -> float:
    """Return the seconds of the run window that were busy and not gate waits."""
    return derive.total_seconds(
        derive.subtract_intervals(
            derive.merge_intervals(derive.clip_intervals(busy, run_start, run_end)),
            derive.merge_intervals(derive.clip_intervals(gates, run_start, run_end)),
        )
    )


def _summarize_counts(rows: Sequence[Mapping[str, Any]]) -> DetectionSummary:
    """Fold DETECTION_COUNTS rows (one per severity and rule) into a summary."""
    severities = {word: [0, 0] for word in SEVERITY_WORDS}
    rules: dict[str, dict[str, Any]] = {}
    newest: datetime | None = None
    for row in rows:
        seen = row.get("newest")
        if isinstance(seen, datetime) and (newest is None or seen > newest):
            newest = seen
        word = SEVERITY_BY_ID.get(_int(row.get("severity_id")), "info")
        count, open_count = _int(row.get("n")), _int(row.get("open"))
        severities[word][0] += count
        severities[word][1] += open_count
        uid = _text(row.get("analytic_uid"))
        rule = rules.setdefault(
            uid,
            {
                "analytic_uid": uid,
                "analytic_name": _text(row.get("analytic_name")),
                "severity": word,  # rows come most severe first
                "count": 0,
                "open": 0,
                "pushed": 0,
            },
        )
        rule["count"] += count
        rule["open"] += open_count
        rule["pushed"] += _int(row.get("pushed"))
    ordered = sorted(
        rules.values(),
        key=lambda r: (
            SEVERITY_WORDS.index(r["severity"]),
            -r["count"],
            r["analytic_uid"],
        ),
    )
    return cast(
        "DetectionSummary",
        {
            "total": sum(count for count, _ in severities.values()),
            "open": sum(open_count for _, open_count in severities.values()),
            "severities": [
                {"severity": word, "count": count, "open": open_count}
                for word, (count, open_count) in severities.items()
            ],
            "rules": ordered,
            "last_seen": _when(newest),
        },
    )


def _time_split(
    busy: Sequence[derive.Interval],
    gates: Sequence[derive.Interval],
    run_start: datetime | None,
    run_end: datetime,
    stored_gate_wait: float,
) -> tuple[float, float]:
    """Return (active seconds, gate-wait seconds) of a run's window.

    Without a run start nothing can be clipped: active time is 0 and the gate
    wait is the stored ``runs_index`` figure.
    """
    if run_start is None:
        return 0.0, stored_gate_wait
    active = _active_seconds(busy, gates, run_start, run_end)
    gate_wait = derive.total_seconds(
        derive.merge_intervals(derive.clip_intervals(gates, run_start, run_end))
    )
    return active, gate_wait


class ClickHouseQueries:  # pylint: disable=too-many-public-methods
    """Read-only queries and the acknowledge write over the crew-dash store."""

    def __init__(
        self,
        reader: Any,
        ack: Any | None = None,
        *,
        clock: Callable[[], datetime] = utcnow,
        canary_clock: derive.CanaryClock | None = None,
    ) -> None:
        """Wrap a reader client and an optional ack client (driver-compatible).

        Both clients need ``query(sql, parameters=...)``; the ack client also
        needs ``command(sql, parameters=...)``. ``clock`` returns the current
        UTC time and exists for tests.
        """
        self._reader = reader
        self._ack = ack
        self._clock = clock
        self.canary_clock = canary_clock or derive.CanaryClock()
        self._down = connection_errors()

    @classmethod
    def from_settings(cls, settings: Settings) -> ClickHouseQueries:
        """Return queries over the configured store as the reader and ack users."""
        return cls(
            lazy_client(settings, settings.store.reader_user),
            lazy_client(settings, settings.store.ack_user),
        )

    # ------------------------------------------------------------------
    # plumbing
    # ------------------------------------------------------------------

    def _rows(
        self,
        statement: str,
        params: Mapping[str, Any] | None = None,
        *,
        ack: bool = False,
    ) -> list[dict[str, Any]]:
        """Run one parameterized SELECT and return its rows as dicts."""
        client = self._ack if ack else self._reader
        if client is None:
            raise StoreUnavailable("no ack client is configured")
        try:
            result = client.query(statement, parameters=dict(params or {}))
        except self._down as exc:
            raise StoreUnavailable("store query failed") from exc
        names = list(result.column_names)
        return [dict(zip(names, row)) for row in result.result_rows]

    def _one(
        self, statement: str, params: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """Run a SELECT that returns exactly one row (aggregates)."""
        rows = self._rows(statement, params)
        return rows[0] if rows else {}

    def _now(self) -> datetime:
        """Return the current UTC time from the injected clock."""
        return to_utc(self._clock())

    # ------------------------------------------------------------------
    # row conversion
    # ------------------------------------------------------------------

    def _run(self, row: Mapping[str, Any]) -> RunSummary:
        """Convert a runs_index row to a RunSummary."""
        started = row.get("started_parsed")
        ended = row.get("ended_parsed")
        if ended is None and row.get("status") == "running":
            ended = self._now()
        duration = seconds_between(
            started if isinstance(started, datetime) else None,
            ended if isinstance(ended, datetime) else None,
        )
        return cast(
            "RunSummary",
            {
                "run_key": _text(row.get("run_key")),
                "workflow_key": _text(row.get("workflow_key")),
                "project": _text(row.get("project")),
                "workflow": _text(row.get("workflow")),
                "run_id": _text(row.get("run_id")),
                "run_number": _opt_int(row.get("run_number")),
                "workflow_file": _text(row.get("workflow_file")),
                "workflow_title": _text(row.get("workflow_title")),
                "category": _text(row.get("category")),
                "status": _text(row.get("status")),
                "started": _text(row.get("started")),
                "ended": None if row.get("ended") is None else _text(row.get("ended")),
                "duration_seconds": duration,
                "steps_declared": _opt_int(row.get("steps_declared")),
                "steps_done": _int(row.get("steps_done")),
                "steps_total": _int(row.get("steps_total")),
                "agents_launched": _int(row.get("agents_launched")),
                "agents_cap": _opt_int(row.get("agents_cap")),
                "retries": _int(row.get("retries")),
                "errors": _int(row.get("errors")),
                "gates_requested": _int(row.get("gates_requested")),
                "gate_wait_seconds": _float(row.get("gate_wait_seconds")),
                "events_total": _int(row.get("events_total")),
                "events_invalid": _int(row.get("events_invalid")),
                "sessions_attributed": _int(row.get("sessions_attributed")),
                "input_tokens": _int(row.get("input_tokens")),
                "output_tokens": _int(row.get("output_tokens")),
                "cost_usd": _float(row.get("cost_usd")),
                "last_event_at": _when(row.get("last_event_at")),
                "has_run_record": bool(row.get("has_run_record")),
            },
        )

    @staticmethod
    def _session(row: Mapping[str, Any]) -> SessionSummary:
        """Convert a sessions row to a SessionSummary."""
        summary: dict[str, Any] = {
            key: _text(row.get(key)) for key in SESSION_TEXT_KEYS
        }
        for key in columns.SESSION_COUNT_COLUMNS:
            summary[key] = _int(row.get(key))
        summary["started_at"] = _when(row.get("started_at"))
        summary["ended_at"] = _when(row.get("ended_at"))
        summary["last_event_at"] = _when(row.get("last_event_at")) or ""
        summary["cost_usd"] = _float(row.get("cost_usd"))
        summary["sources"] = _strings(row.get("sources"))
        return cast("SessionSummary", summary)

    @staticmethod
    def _detection(row: Mapping[str, Any]) -> Detection:
        """Convert a detections row to a Detection (evidence pointers only)."""
        params = _json_object(row.get("evidence_params"))
        return cast(
            "Detection",
            {
                "finding_uid": _text(row.get("finding_uid")),
                "analytic_uid": _text(row.get("analytic_uid")),
                "analytic_name": _text(row.get("analytic_name")),
                "finding_title": _text(row.get("finding_title")),
                "message": _text(row.get("message")),
                "tier": _int(row.get("tier")),
                "severity_id": _int(row.get("severity_id")),
                "severity": _text(row.get("severity")),
                "status_id": _int(row.get("status_id")),
                "status": _text(row.get("status")),
                "activity_id": _int(row.get("activity_id")),
                "class_uid": _int(row.get("class_uid")),
                "category_uid": _int(row.get("category_uid")),
                "type_uid": _int(row.get("type_uid")),
                "time": _when(row.get("time")) or "",
                "first_seen_time": _when(row.get("first_seen_time")) or "",
                "last_seen_time": _when(row.get("last_seen_time")) or "",
                "count": _int(row.get("count")),
                "project": _text(row.get("project")),
                "workflow": _text(row.get("workflow")),
                "run_id": _text(row.get("run_id")),
                "run_key": _text(row.get("run_key")),
                "session_id": _text(row.get("session_id")),
                "agent_id": _text(row.get("agent_id")),
                "push_decision": _text(row.get("push_decision")),
                "evidence": {
                    "event_ids": _strings(row.get("evidence_event_ids")),
                    "tables": _strings(row.get("evidence_tables")),
                    "params": params,
                },
                "acknowledged": bool(row.get("acknowledged")),
                "acknowledged_at": _when(row.get("acknowledged_at")),
                "acknowledged_by": _text(row.get("acknowledged_by")),
            },
        )

    @staticmethod
    def _health(row: Mapping[str, Any], prefix: str = "") -> HealthCheck:
        """Convert a pipeline_health row (or an argMax row) to a HealthCheck."""
        status = _text(row.get(f"{prefix}status"))
        return cast(
            "HealthCheck",
            {
                "component": _text(row.get("component")),
                "check_name": _text(row.get("check_name")),
                "status": status if status in HEALTH_RANK else "unknown",
                "value": _opt_float(row.get(f"{prefix}value")),
                "unit": _text(row.get(f"{prefix}unit")),
                "detail": _json_object(row.get(f"{prefix}detail")),
                "observed_at": _when(row.get(f"{prefix}observed_at")) or "",
            },
        )

    @staticmethod
    def _totals(row: Mapping[str, Any]) -> Totals:
        """Convert ``t_``-prefixed aggregate cells to Totals."""
        totals: dict[str, Any] = {}
        for key in TOTAL_KEYS:
            cell = row.get(f"t_{key}")
            totals[key] = _float(cell) if key in FLOAT_TOTALS else _int(cell)
        return cast("Totals", totals)

    def _group_totals(
        self, statement: str, window: Mapping[str, str]
    ) -> list[GroupTotals]:
        """Return Totals grouped by the statement's ``grp`` column."""
        groups: list[GroupTotals] = []
        for row in self._rows(statement, window):
            item: dict[str, Any] = dict(self._totals(row))
            item["group"] = _text(row.get("grp"))
            groups.append(cast("GroupTotals", item))
        return groups

    # ------------------------------------------------------------------
    # overview and statistics
    # ------------------------------------------------------------------

    def _runs_where(self, **filters: Any) -> list[RunSummary]:
        """Run RUNS_LIST with sentinel defaults for absent filters."""
        params = {
            "project": filters.get("project") or "",
            "workflow": filters.get("workflow") or "",
            "workflow_key": filters.get("workflow_key") or "",
            "status": filters.get("status") or "",
            "since": filters.get("since") or "",
            "limit": int(filters.get("limit", 100)),
            "offset": int(filters.get("offset", 0)),
        }
        return [self._run(row) for row in self._rows(sql.RUNS_LIST, params)]

    def _sessions_where(self, **filters: Any) -> list[SessionSummary]:
        """Run SESSIONS_LIST with sentinel defaults for absent filters."""
        attributed = filters.get("attributed")
        params = {
            "session_id": filters.get("session_id") or "",
            "state": filters.get("state") or "",
            "run_key": filters.get("run_key") or "",
            "attributed": -1 if attributed is None else int(bool(attributed)),
            "since": filters.get("since") or "",
            "limit": int(filters.get("limit", 100)),
            "offset": int(filters.get("offset", 0)),
        }
        return [self._session(row) for row in self._rows(sql.SESSIONS_LIST, params)]

    def overview(self) -> Overview:
        """Return what is running now and today's totals."""
        now = self._now()
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        counts = self._one(sql.ACTIVE_COUNTS)
        window = {
            "since": iso_required(day_start),
            "until": iso_required(now + timedelta(hours=1)),
        }
        return cast(
            "Overview",
            {
                "generated_at": iso_required(now),
                "running_runs": self._runs_where(
                    status="running", limit=OVERVIEW_LIMIT
                ),
                "active_sessions": self._sessions_where(
                    state="active", limit=OVERVIEW_LIMIT
                ),
                "active_session_count": _int(counts.get("a_sessions")),
                "active_agent_count": _int(counts.get("a_agents")),
                "today": self._totals(self._one(sql.TOTALS, window)),
            },
        )

    def stats(self, *, since: str | None = None, until: str | None = None) -> Stats:
        """Return cross-workflow statistics for a window (default: 30 days)."""
        end = parse_query_time(until) if until else self._now()
        start = (
            parse_query_time(since)
            if since
            else end - timedelta(days=STATS_DEFAULT_DAYS)
        )
        if start > end:
            raise ValueError("since is after until")
        window = {"since": iso_required(start), "until": iso_required(end)}
        runs = self._one(sql.RUN_DURATIONS, window)
        steps = self._one(sql.STEP_DURATIONS, window)
        run_p50, run_p95 = (
            _quantiles(runs.get("d_q")) if _int(runs.get("d_n")) else (None, None)
        )
        step_p50, step_p95 = (
            _quantiles(steps.get("d_q")) if _int(steps.get("d_n")) else (None, None)
        )
        return cast(
            "Stats",
            {
                "since": window["since"],
                "until": window["until"],
                "totals": self._totals(self._one(sql.TOTALS, window)),
                "by_model": self._group_totals(sql.TOTALS_BY_MODEL, window),
                "by_agent_kind": self._group_totals(sql.TOTALS_BY_AGENT_KIND, window),
                "by_workflow": self._group_totals(sql.TOTALS_BY_WORKFLOW, window),
                "run_p50_seconds": run_p50,
                "run_p95_seconds": run_p95,
                "step_p50_seconds": step_p50,
                "step_p95_seconds": step_p95,
                "agents_cap_sum": _int(runs.get("d_cap_sum")),
            },
        )

    def otel_usage(
        self,
        *,
        session_id: str | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> dict[str, float]:
        """Return API usage straight from the OTel exporter tables, deduplicated.

        Log records count once per ``(session.id, event.sequence)`` and spans
        once per ``(TraceId, SpanId)``, because the exporter is at-least-once.
        Input tokens follow the GenAI mapping: input + cache read + cache write.
        Exporter column names are unverified.
        """
        end = parse_query_time(until) if until else self._now()
        start = parse_query_time(since) if since else end - timedelta(days=1)
        params = {
            "session_id": session_id or "",
            "since": iso_required(start),
            "until": iso_required(end),
        }
        logs = self._one(sql.OTEL_LOG_USAGE, params)
        return {
            "api_requests": float(_int(logs.get("u_api_requests"))),
            "input_tokens": float(_int(logs.get("u_input_tokens"))),
            "output_tokens": float(_int(logs.get("u_output_tokens"))),
            "cache_read_tokens": float(_int(logs.get("u_cache_read_tokens"))),
            "cache_creation_tokens": float(_int(logs.get("u_cache_creation_tokens"))),
            "cost_usd": _float(logs.get("u_cost_usd")),
        }

    def otel_span_usage(
        self,
        *,
        session_id: str | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> dict[str, float]:
        """Return llm_request span usage deduplicated on (TraceId, SpanId)."""
        end = parse_query_time(until) if until else self._now()
        start = parse_query_time(since) if since else end - timedelta(days=1)
        params = {
            "session_id": session_id or "",
            "since": iso_required(start),
            "until": iso_required(end),
        }
        spans = self._one(sql.OTEL_SPAN_USAGE, params)
        return {
            "llm_requests": float(_int(spans.get("u_llm_requests"))),
            "input_tokens": float(_int(spans.get("u_input_tokens"))),
            "output_tokens": float(_int(spans.get("u_output_tokens"))),
            "cache_read_tokens": float(_int(spans.get("u_cache_read_tokens"))),
            "cache_creation_tokens": float(_int(spans.get("u_cache_creation_tokens"))),
        }

    # ------------------------------------------------------------------
    # workflows and runs
    # ------------------------------------------------------------------

    def _workflow_rows(self, workflow_key: str = "") -> list[WorkflowSummary]:
        """Return workflow summaries, optionally for one key."""
        summaries: list[WorkflowSummary] = []
        for row in self._rows(sql.WORKFLOWS, {"workflow_key": workflow_key}):
            summaries.append(
                cast(
                    "WorkflowSummary",
                    {
                        "workflow_key": _text(row.get("workflow_key")),
                        "project": _text(row.get("project")),
                        "workflow": _text(row.get("workflow")),
                        "workflow_title": _text(row.get("w_title")),
                        "category": _text(row.get("w_category")),
                        "runs": _int(row.get("w_runs")),
                        "runs_running": _int(row.get("w_running")),
                        "last_run_key": _text(row.get("w_last_run_key")),
                        "last_run_status": _text(row.get("w_last_status")),
                        "last_started": _text(row.get("w_last_started")),
                    },
                )
            )
        return summaries

    def workflows(self) -> list[WorkflowSummary]:
        """Return every workflow seen, newest run first."""
        return self._workflow_rows()

    def workflow(self, workflow_key: str) -> WorkflowDetail | None:
        """Return one workflow with its recent runs and its trend across runs."""
        found = self._workflow_rows(workflow_key)
        if not found:
            return None
        runs = self._runs_where(workflow_key=workflow_key, limit=TREND_RUNS)
        trend = [
            {
                "run_key": run["run_key"],
                "run_id": run["run_id"],
                "started": run["started"],
                "status": run["status"],
                "duration_seconds": run["duration_seconds"],
                "steps_done": run["steps_done"],
                "retries": run["retries"],
                "errors": run["errors"],
                "agents_launched": run["agents_launched"],
                "input_tokens": run["input_tokens"],
                "output_tokens": run["output_tokens"],
                "cost_usd": run["cost_usd"],
            }
            for run in reversed(runs)
        ]
        detail: dict[str, Any] = dict(found[0])
        detail["recent_runs"] = runs[:RECENT_RUNS]
        detail["trend"] = trend
        return cast("WorkflowDetail", detail)

    def runs(  # pylint: disable=too-many-arguments
        self,
        *,
        project: str | None = None,
        workflow: str | None = None,
        status: str | None = None,
        since: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[RunSummary]:
        """Return runs, newest first."""
        since_text = iso_required(parse_query_time(since)) if since else ""
        return self._runs_where(
            project=project,
            workflow=workflow,
            status=status,
            since=since_text,
            limit=limit,
            offset=offset,
        )

    def run(self, run_key: str) -> RunSummary | None:
        """Return one run, or None."""
        rows = self._rows(sql.RUNS_BY_KEY, {"run_key": run_key})
        return self._run(rows[0]) if rows else None

    def run_document(self, run_key: str) -> RunDocument | None:
        """Return the newest run.json snapshot, or a document built from the ledger."""
        run = self.run(run_key)
        if run is None:
            return None
        rows = self._rows(sql.RUN_DOCUMENT, {"run_key": run_key})
        if rows:
            document = derive.detail_object(rows[0].get("document"))
            if document is not None:
                return document
            LOG.warning("run record of %s is not a JSON object; using ledger", run_key)
        steps = self._steps_for(run)
        events = self.run_events(run_key, limit=derive.RUN_DOCUMENT_MAX_EVENTS * 2)
        return derive.build_run_document(run, steps, events)

    def run_events(
        self, run_key: str, *, after: int | None = None, limit: int = 500
    ) -> list[LedgerEvent]:
        """Return a run's ledger lines in line order (valid or not), after a line."""
        params = {"run_key": run_key, "after": max(0, after or 0), "limit": int(limit)}
        events: list[LedgerEvent] = []
        for row in self._rows(sql.LEDGER_EVENTS, params):
            events.append(
                cast(
                    "LedgerEvent",
                    {
                        "event_id": _text(row.get("event_id")),
                        "line_no": _int(row.get("line_no")),
                        "ts": _text(row.get("ts")),
                        "level": _text(row.get("level")),
                        "step": _text(row.get("step")),
                        "event": _text(row.get("event")),
                        "message": _text(row.get("message")),
                        "detail": derive.detail_object(row.get("detail")),
                        "node": _text(row.get("node")),
                        "valid": bool(row.get("valid")),
                        "invalid_reasons": _strings(row.get("invalid_reasons")),
                        "ts_out_of_order": bool(row.get("ts_out_of_order")),
                        "ingested_at": _when(row.get("ingested_at")) or "",
                    },
                )
            )
        return events

    def _declared_steps(self, run_key: str) -> list[Mapping[str, Any]] | None:
        """Return ``steps[]`` of the newest run record, or None without one."""
        rows = self._rows(sql.RUN_DECLARED_STEPS, {"run_key": run_key})
        steps = derive.detail_list(rows[0].get("steps")) if rows else None
        if steps is None:
            return None
        return [item for item in steps if isinstance(item, dict)]

    def _gates(self, run_key: str) -> list[derive.GateInterval]:
        """Return the run's gate intervals from its ledger."""
        lines = [
            {
                "step": row.get("step"),
                "event": row.get("event"),
                "ts": row.get("ts_parsed"),
                "detail": row.get("detail"),
            }
            for row in self._rows(sql.GATE_LINES, {"run_key": run_key})
        ]
        return derive.pair_gates(lines)

    def _steps_for(
        self, run: RunSummary, gates: Sequence[derive.GateInterval] | None = None
    ) -> list[StepRow]:
        """Return the merged declared and observed steps of a run.

        ``gates`` are the run's gate intervals when the caller has them already.
        """
        run_key = run["run_key"]
        facts = self._rows(sql.STEP_FACTS, {"run_key": run_key})
        if gates is None:
            gates = self._gates(run_key)
        return derive.merge_steps(
            run_key,
            self._declared_steps(run_key),
            facts,
            derive.gate_totals(gates),
            run["status"],
        )

    def steps(self, run_key: str) -> list[StepRow]:
        """Return the declared and observed steps of a run, in order."""
        run = self.run(run_key)
        return [] if run is None else self._steps_for(run)

    def step_timeline(  # pylint: disable=too-many-locals
        self, run_key: str, step_id: str
    ) -> StepTimeline | None:
        """Return a step's ledger, session, agent, and tool bars."""
        run = self.run(run_key)
        if run is None:
            return None
        step = next(
            (row for row in self._steps_for(run) if row["step_id"] == step_id), None
        )
        bars = self._rows(sql.NODE_BARS, {"run_key": run_key, "step": step_id})
        if step is None and not bars:
            return None
        items: list[TimelineItem] = [self._node_bar(row, step_id, step) for row in bars]
        start = parse_stamp(step["started"]) if step else None
        end = parse_stamp(step["ended"]) if step else None
        starts = [
            row["b_start"] for row in bars if isinstance(row.get("b_start"), datetime)
        ]
        ends = [row["b_end"] for row in bars if isinstance(row.get("b_end"), datetime)]
        start = start or (min(starts) if starts else None)
        end = end or (max(ends) if ends else None) or self._now()
        if start is not None:
            items.extend(self._session_bars(run_key, to_utc(start), to_utc(end)))
        return cast(
            "StepTimeline", {"run_key": run_key, "step_id": step_id, "items": items}
        )

    @staticmethod
    def _node_bar(
        row: Mapping[str, Any], step_id: str, step: StepRow | None
    ) -> TimelineItem:
        """Return the ledger bar of one sub-step node."""
        started = (
            row.get("b_start") if isinstance(row.get("b_start"), datetime) else None
        )
        ended = row.get("b_end") if isinstance(row.get("b_end"), datetime) else None
        if row.get("last_event") == "error":
            status = "failed"
        elif step is not None and step["ended"]:
            status = "done"
        else:
            status = "running"
        node = _text(row.get("node"))
        return cast(
            "TimelineItem",
            {
                "kind": "ledger",
                "item_id": _text(row.get("first_event_id")),
                "label": node or step_id,
                "node": node,
                "session_id": "",
                "agent_id": "",
                "tool_name": "",
                "started_at": iso(started),
                "ended_at": iso(ended),
                "duration_seconds": seconds_between(started, ended),
                "status": status,
            },
        )

    def _session_bars(  # pylint: disable=too-many-locals
        self, run_key: str, start: datetime, end: datetime
    ) -> list[TimelineItem]:
        """Return session, agent, and tool bars of the run's sessions in a window."""
        items: list[TimelineItem] = []
        for session in self._sessions_where(run_key=run_key, limit=1000):
            s_start = parse_stamp(session["started_at"]) or parse_stamp(
                session["last_event_at"]
            )
            s_end = parse_stamp(session["ended_at"]) or parse_stamp(
                session["last_event_at"]
            )
            if s_start is None or s_end is None or s_end < start or s_start > end:
                continue
            bar_start, bar_end = max(s_start, start), min(s_end, end)
            items.append(
                cast(
                    "TimelineItem",
                    {
                        "kind": "session",
                        "item_id": session["session_id"],
                        "label": f"session {session['session_id'][:8]}",
                        "node": "",
                        "session_id": session["session_id"],
                        "agent_id": "",
                        "tool_name": "",
                        "started_at": iso(bar_start),
                        "ended_at": iso(bar_end),
                        "duration_seconds": seconds_between(bar_start, bar_end),
                        "status": SESSION_BAR_STATUS.get(session["state"], "idle"),
                    },
                )
            )
        window = {
            "run_key": run_key,
            "since": iso_required(start),
            "until": iso_required(end),
        }
        agents: dict[tuple[str, str], dict[str, Any]] = {}
        tools: dict[str, dict[str, Any]] = {}
        for row in self._rows(sql.RUN_HOOK_EVENTS, window):
            name = row.get("hook_event_name")
            moment = row.get("ts_parsed")
            if name in ("SubagentStart", "SubagentStop"):
                key = (_text(row.get("session_id")), _text(row.get("agent_id")))
                span = agents.setdefault(key, {"type": _text(row.get("agent_type"))})
                span["start" if name == "SubagentStart" else "end"] = moment
            elif row.get("tool_use_id"):
                span = tools.setdefault(
                    _text(row.get("tool_use_id")),
                    {
                        "session": _text(row.get("session_id")),
                        "agent": _text(row.get("agent_id")),
                        "tool": _text(row.get("tool_name")),
                    },
                )
                if name == "PreToolUse":
                    span["start"] = moment
                elif name in CLOSING_TOOL_EVENTS:
                    span["end"] = moment
                    span["closing"] = name
        for (session_id, agent_id), span in agents.items():
            items.append(
                cast(
                    "TimelineItem",
                    {
                        "kind": "agent",
                        "item_id": agent_id,
                        "label": span["type"] or agent_id,
                        "node": "",
                        "session_id": session_id,
                        "agent_id": agent_id,
                        "tool_name": "",
                        "started_at": iso(span.get("start")),
                        "ended_at": iso(span.get("end")),
                        "duration_seconds": seconds_between(
                            span.get("start"), span.get("end")
                        ),
                        "status": "done" if span.get("end") else "running",
                    },
                )
            )
        tool_status = {
            "PostToolUse": "done",
            "PostToolUseFailure": "failed",
            "PermissionDenied": "denied",
        }
        for tool_use_id, span in tools.items():
            closing = str(span.get("closing"))
            items.append(
                cast(
                    "TimelineItem",
                    {
                        "kind": "tool",
                        "item_id": tool_use_id,
                        "label": span["tool"] or "tool",
                        "node": "",
                        "session_id": span["session"],
                        "agent_id": span["agent"],
                        "tool_name": span["tool"],
                        "started_at": iso(span.get("start")),
                        "ended_at": iso(span.get("end")),
                        "duration_seconds": seconds_between(
                            span.get("start"), span.get("end")
                        ),
                        "status": tool_status.get(closing, "running"),
                    },
                )
            )
        return items

    def efficiency(self, run_key: str) -> Efficiency | None:
        """Return a run's efficiency figures."""
        run = self.run(run_key)
        if run is None:
            return None
        now = self._now()
        intervals = self._gates(run_key)
        steps = self._steps_for(run, intervals)
        run_start = parse_stamp(run["started"])
        run_end = parse_stamp(run["ended"]) or now
        wall = seconds_between(run_start, run_end)
        timed = _timed_steps(steps)
        if run_start is not None:
            timed = derive.clip_timed(timed, run_start, run_end)
        cp_seconds, cp_steps = derive.critical_path(timed)
        sessions = self._sessions_where(run_key=run_key, limit=1000)
        # A gate still open waits until now; the same intervals leave the
        # active time and make the gate wait, so an open gate never lands in
        # the unattributed time.
        active, gate_wait = _time_split(
            _busy_intervals(steps, sessions, run_end),
            [(gate.requested, gate.resolved or now) for gate in intervals],
            run_start,
            run_end,
            run["gate_wait_seconds"],
        )
        return cast(
            "Efficiency",
            {
                "run_key": run_key,
                "wall_seconds": wall,
                "critical_path_seconds": cp_seconds,
                "critical_path_share": (
                    cp_seconds / wall if cp_seconds is not None and wall else None
                ),
                "critical_path_steps": cp_steps,
                "active_seconds": active,
                "gate_wait_seconds": gate_wait,
                "unattributed_seconds": max(0.0, (wall or 0.0) - active - gate_wait),
                "retry_amplification": self._retry_amplification(run_key),
                "agents_launched": run["agents_launched"],
                "agents_cap": run["agents_cap"],
                "fan_out_peak": derive.fan_out_peak(self._fan_events(run_key)),
                "computed_at": iso_required(now),
            },
        )

    def _retry_amplification(self, run_key: str) -> float | None:
        """Return the run's attempts per distinct work item (None without items)."""
        items = self._one(sql.ITEM_FACTS, {"run_key": run_key})
        attempts = _int(items.get("i_done")) + _int(items.get("i_retries"))
        distinct = _int(items.get("i_keyed")) + _int(items.get("i_unkeyed"))
        return derive.retry_amplification(attempts, distinct)

    def _fan_events(self, run_key: str) -> list[tuple[datetime, str, str, str]]:
        """Return (time, hook event, session, agent) of the run's sub-agent events."""
        return [
            (
                to_utc(row["ts_parsed"]),
                _text(row.get("hook_event_name")),
                _text(row.get("session_id")),
                _text(row.get("agent_id")),
            )
            for row in self._rows(sql.SUBAGENT_EVENTS, {"run_key": run_key})
            if isinstance(row.get("ts_parsed"), datetime)
        ]

    # ------------------------------------------------------------------
    # sessions
    # ------------------------------------------------------------------

    def run_sessions(self, run_key: str) -> list[SessionSummary]:
        """Return the sessions attributed to a run."""
        return self._sessions_where(run_key=run_key, limit=1000)

    def sessions(  # pylint: disable=too-many-arguments
        self,
        *,
        state: str | None = None,
        run_key: str | None = None,
        attributed: bool | None = None,
        since: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[SessionSummary]:
        """Return sessions, most recently active first."""
        since_text = iso_required(parse_query_time(since)) if since else ""
        return self._sessions_where(
            state=state,
            run_key=run_key,
            attributed=attributed,
            since=since_text,
            limit=limit,
            offset=offset,
        )

    def session(self, session_id: str) -> SessionSummary | None:
        """Return one session, or None."""
        found = self._sessions_where(session_id=session_id, limit=1)
        return found[0] if found else None

    def agent_links(self, session_id: str) -> list[AgentLink]:
        """Return the strongest lineage link of every sub-agent in a session."""
        stops = {
            _text(row.get("agent_id")): row.get("stopped_at")
            for row in self._rows(sql.AGENT_STOPS, {"session_id": session_id})
        }
        links: list[AgentLink] = []
        for row in self._rows(sql.AGENT_LINKS, {"session_id": session_id}):
            agent_id = _text(row.get("agent_id"))
            links.append(
                cast(
                    "AgentLink",
                    {
                        "session_id": _text(row.get("session_id")),
                        "agent_id": agent_id,
                        "agent_type": _text(row.get("l_agent_type")),
                        "parent_agent_id": _text(row.get("l_parent")),
                        "spawn_tool_use_id": _text(row.get("l_spawn")),
                        "candidate_tool_use_ids": _strings(row.get("l_candidates")),
                        "link_method": _text(row.get("l_method")),
                        "spawned_at": _when(row.get("l_spawned_at")),
                        "ended_at": _when(stops.get(agent_id)),
                        "evidence_event_ids": _strings(row.get("l_evidence")),
                    },
                )
            )
        links.sort(
            key=lambda link: (
                link["spawned_at"] is None,
                link["spawned_at"] or "",
                link["agent_id"],
            )
        )
        return links

    def tool_calls(
        self, session_id: str, *, agent_id: str | None = None
    ) -> list[ToolCall]:
        """Return a session's tool calls in start order."""
        calls: list[ToolCall] = []
        for row in self._rows(sql.TOOL_CALLS, {"session_id": session_id}):
            agent = _text(row.get("c_pre_agent")) or _text(row.get("c_any_agent"))
            if agent_id is not None and agent != agent_id:
                continue
            started = (
                row.get("c_started")
                if isinstance(row.get("c_started"), datetime)
                else None
            )
            ended = (
                row.get("c_ended") if isinstance(row.get("c_ended"), datetime) else None
            )
            duration_ms = row.get("c_duration_ms")
            if _int(row.get("c_denied")):
                outcome = "denied"
            elif _int(row.get("c_fail")):
                outcome = "failure"
            elif _int(row.get("c_ok")):
                outcome = "success"
            else:
                outcome = "open"
            calls.append(
                cast(
                    "ToolCall",
                    {
                        "tool_use_id": _text(row.get("tool_use_id")),
                        "session_id": session_id,
                        "agent_id": agent,
                        "tool_name": _text(row.get("c_tool_name")),
                        "started_at": iso(started),
                        "ended_at": iso(ended),
                        "duration_seconds": (
                            _int(duration_ms) / 1000.0
                            if duration_ms is not None
                            else seconds_between(started, ended)
                        ),
                        "outcome": outcome,
                        "tool_input_sha256": _text(row.get("c_sha")),
                        "tool_input_bytes": _int(row.get("c_in_bytes")),
                        "tool_response_bytes": _int(row.get("c_out_bytes")),
                        "injection_flag": bool(row.get("c_injection")),
                        "sensitive_path_flag": bool(row.get("c_sensitive")),
                    },
                )
            )
        return calls

    # ------------------------------------------------------------------
    # detections
    # ------------------------------------------------------------------

    def _detections_where(
        self, filters: Mapping[str, Any], *, ack: bool = False
    ) -> list[Detection]:
        """Run DETECTIONS_LIST with sentinel defaults for absent filters.

        ``filters`` holds any of ``finding_uid``, the ``detections`` filters, and
        ``limit``/``offset``; a missing or None filter means "no filter".
        """
        acknowledged = filters.get("acknowledged")
        severity = filters.get("severity")
        if severity is not None and severity not in SEVERITY_ID:
            raise ValueError("unknown severity")
        params = {
            "finding_uid": filters.get("finding_uid") or "",
            "severity_id": SEVERITY_ID[severity] if severity else 0,
            "status": filters.get("status") or "",
            "analytic_uid": filters.get("analytic_uid") or "",
            "acknowledged": -1 if acknowledged is None else int(bool(acknowledged)),
            "run_key": filters.get("run_key") or "",
            "session_id": filters.get("session_id") or "",
            "since": filters.get("since") or "",
            "limit": int(filters.get("limit", 100)),
            "offset": int(filters.get("offset", 0)),
        }
        rows = self._rows(sql.DETECTIONS_LIST, params, ack=ack)
        return [self._detection(row) for row in rows]

    def detections(  # pylint: disable=too-many-arguments
        self,
        *,
        severity: str | None = None,
        status: str | None = None,
        analytic_uid: str | None = None,
        acknowledged: bool | None = None,
        run_key: str | None = None,
        session_id: str | None = None,
        since: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Detection]:
        """Return detections, newest first."""
        since_text = iso_required(parse_query_time(since)) if since else ""
        return self._detections_where(
            {
                "severity": severity,
                "status": status,
                "analytic_uid": analytic_uid,
                "acknowledged": acknowledged,
                "run_key": run_key,
                "session_id": session_id,
                "since": since_text,
                "limit": limit,
                "offset": offset,
            }
        )

    def detection_summary(  # pylint: disable=too-many-arguments
        self,
        *,
        status: str | None = None,
        analytic_uid: str | None = None,
        acknowledged: bool | None = None,
        run_key: str | None = None,
        session_id: str | None = None,
        since: str | None = None,
    ) -> DetectionSummary:
        """Return counts by severity and rule over every matching detection."""
        params = {
            "status": status or "",
            "analytic_uid": analytic_uid or "",
            "acknowledged": -1 if acknowledged is None else int(bool(acknowledged)),
            "run_key": run_key or "",
            "session_id": session_id or "",
            "since": iso_required(parse_query_time(since)) if since else "",
        }
        return _summarize_counts(self._rows(sql.DETECTION_COUNTS, params))

    def detection(self, finding_uid: str) -> Detection | None:
        """Return one detection, or None."""
        found = self._detections_where({"finding_uid": finding_uid, "limit": 1})
        return found[0] if found else None

    def acknowledge_detection(
        self, finding_uid: str, *, acknowledged_by: str = "operator"
    ) -> Detection | None:
        """Acknowledge a detection as the ack user; idempotent (AckWriter)."""
        if self._ack is None:
            raise StoreUnavailable("no ack client is configured")
        by_uid = {"finding_uid": finding_uid, "limit": 1}
        current = self._detections_where(by_uid, ack=True)
        if not current:
            return None
        if current[0]["acknowledged"]:
            return current[0]
        params = {
            "finding_uid": finding_uid,
            "at": iso_required(self._now()),
            "by": acknowledged_by,
        }
        try:
            self._ack.command(sql.ACKNOWLEDGE, parameters=params)
        except self._down as exc:
            raise StoreUnavailable("store write failed") from exc
        updated = self._detections_where(by_uid, ack=True)
        return updated[0] if updated else None

    def catalog(self) -> list[CatalogRule]:
        """Return the loaded detection rules."""
        rules: list[CatalogRule] = []
        for row in self._rows(sql.CATALOG):
            rules.append(
                cast(
                    "CatalogRule",
                    {
                        "analytic_uid": _text(row.get("analytic_uid")),
                        "title": _text(row.get("title")),
                        "tier": _int(row.get("tier")),
                        "severity": _text(row.get("severity")),
                        "severity_id": _int(row.get("severity_id")),
                        "rule_status": _text(row.get("rule_status")),
                        "schedule_kind": _text(row.get("schedule_kind")),
                        "every_seconds": _opt_int(row.get("every_seconds")),
                        "inputs": _strings(row.get("inputs")),
                        "params": _json_object(row.get("params")),
                        "refs": _strings(row.get("refs")),
                        "budget_route": _text(row.get("budget_route")),
                        "max_per_day": _opt_int(row.get("max_per_day")),
                        "rule_sha256": _text(row.get("rule_sha256")),
                        "loaded_at": _when(row.get("ingested_at")) or "",
                    },
                )
            )
        return rules

    # ------------------------------------------------------------------
    # pipeline health and the event stream
    # ------------------------------------------------------------------

    def _canary(self, row: Mapping[str, Any] | None, now: datetime) -> CanaryLag:
        """Return the canary lag for the newest canary row (or none)."""
        written = row.get("observed_at") if row else None
        stored = row.get("ingested_at") if row else None
        screen: float | None = None
        store_lag: float | None = None
        if isinstance(written, datetime):
            self.canary_clock.record(written, now)
            screen = max(0.0, (now - to_utc(written)).total_seconds())
            value = row.get("value") if row else None
            store_lag = (
                _opt_float(value)
                if value is not None
                else seconds_between(
                    written, stored if isinstance(stored, datetime) else None
                )
            )
        return cast(
            "CanaryLag",
            {
                "last_written_at": _when(written),
                "last_stored_at": _when(stored),
                "store_lag_seconds": store_lag,
                "screen_lag_seconds": screen,
                "p95_screen_lag_seconds_30m": self.canary_clock.p95(now),
                "target_seconds": CANARY_TARGET_SECONDS,
            },
        )

    def pipeline_health(self) -> PipelineHealth:
        """Return pipeline health with canary lag."""
        now = self._now()
        checks = derive.mark_stale(
            (self._health(row, "h_") for row in self._rows(sql.HEALTH_LATEST)), now
        )
        canary_rows = self._rows(sql.CANARY_LATEST)
        seal = self._one(sql.LAST_SEAL)
        failures = self._one(sql.VALIDATION_FAILURES)
        worst = max((HEALTH_RANK[check["status"]] for check in checks), default=1)
        status = next(name for name, rank in HEALTH_RANK.items() if rank == worst)
        queue = [
            c["value"]
            for c in checks
            if c["component"] == "collector" and c["check_name"] == "queue"
        ]
        disk = [
            c["value"]
            for c in checks
            if c["check_name"] == "disk_free" and c["value"] is not None
        ]
        return cast(
            "PipelineHealth",
            {
                "generated_at": iso_required(now),
                "status": status,
                "canary": self._canary(canary_rows[0] if canary_rows else None, now),
                "checks": checks,
                "validation_failures_24h": _int(failures.get("v_failed")),
                "collector_queue_size": queue[0] if queue else None,
                "disk_free_bytes": min(disk) if disk else None,
                "last_audit_seal_at": (
                    _when(seal.get("s_last")) if _int(seal.get("s_n")) else None
                ),
            },
        )

    def _stream_data(self, kind: str, row: Mapping[str, Any], now: datetime) -> Any:
        """Convert one changed row to the StreamEvent payload of its type."""
        if kind == "detection":
            return self._detection(row)
        if kind == "run":
            return self._run(row)
        if kind == "session":
            return self._session(row)
        if kind == "health":
            return self._health(row)
        return self._canary(row, now)

    def stream_events(  # pylint: disable=too-many-locals
        self,
        *,
        after: str | None = None,
        types: Sequence[StreamType] | None = None,
        limit: int = 200,
    ) -> list[StreamEvent]:
        """Return stream events after an ``ingested_at`` cursor, oldest first.

        The cursor is ``<ingested_at epoch ms>-<sequence>``; the sequence orders
        changes that share a millisecond by type, then by row key. Without a
        cursor the stream replays the last five minutes.
        """
        now = self._now()
        if after:
            after_ms, after_seq = derive.parse_cursor(after)
        else:
            after_ms, after_seq = epoch_ms(now - STREAM_REPLAY), -1
        wanted = [kind for kind in STREAM_TYPES if not types or kind in types]
        changes: list[tuple[int, int, int, Mapping[str, Any]]] = []
        for rank, kind in enumerate(STREAM_TYPES):
            if kind not in wanted:
                continue
            rows = self._rows(
                STREAM_SQL[kind], {"after_ms": after_ms, "limit": int(limit)}
            )
            changes.extend(
                (_int(row.get("c_ms")), rank, index, row)
                for index, row in enumerate(rows)
            )
        changes.sort(key=lambda item: (item[0], item[1], item[2]))
        events: list[StreamEvent] = []
        sequence = 0
        previous_ms = -1
        for change_ms, rank, _, row in changes:
            sequence = sequence + 1 if change_ms == previous_ms else 0
            previous_ms = change_ms
            if (change_ms, sequence) <= (after_ms, after_seq):
                continue
            kind = STREAM_TYPES[rank]
            events.append(
                cast(
                    "StreamEvent",
                    {
                        "id": derive.make_cursor(change_ms, sequence),
                        "type": kind,
                        "ingested_at": _when(row.get("ingested_at"))
                        or iso_required(EPOCH),
                        "data": self._stream_data(kind, row, now),
                    },
                )
            )
            if len(events) >= limit:
                break
        return events
