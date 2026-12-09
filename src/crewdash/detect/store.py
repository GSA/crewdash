"""ClickHouse access for the detect service.

Reads use parameterized SQL (``{name:Type}`` placeholders bound by the
server) and select meta columns only: for content-class columns the loader
asks ClickHouse for the *names* of the non-NULL ones, never their values.
The OTel exporter tables are owned by the collector and may be absent (a
fresh store, or the test database); their loaders then return nothing. Their
column names (Timestamp, LogAttributes, SpanAttributes, ...) are the exporter
defaults recorded as unverified in contracts/fields.csv.
"""

from __future__ import annotations

import importlib
import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from crewdash.common import columns
from crewdash.common.connection import client_kwargs
from crewdash.detect.engine import Acknowledgement, Known
from crewdash.detect.model import (
    ContentFlags,
    Dataset,
    HealthReading,
    HookEvent,
    LedgerLine,
    OtelLog,
    RunInfo,
    RunRecord,
    SessionInfo,
    Span,
    ToolDaily,
    iso,
    parse_ts,
    sha256_hex,
)

LOG = logging.getLogger("crewdash.detect.store")

HOOK_CONTENT_COLUMNS: Final[tuple[str, ...]] = columns.HOOK_CONTENT_FIELDS
STAMP_COLUMNS: Final[frozenset[str]] = frozenset(
    {
        "time",
        "first_seen_time",
        "last_seen_time",
        "acknowledged_at",
        "ingested_at",
        "observed_at",
    }
)
SEVERITY_FROM_OCSF: Final[Mapping[str, str]] = {
    "Informational": "info",
    "Low": "low",
    "Medium": "medium",
    "High": "high",
}
# Every query is a constant; values travel only as server-bound parameters
# ({since:...}, {until:...}, {name:String}).
HOOK_SQL: Final[str] = (
    "SELECT event_id, ts_parsed, hook_event_name, session_id, prompt_id, cwd, "
    "permission_mode, agent_id, agent_type, tool_name, tool_use_id, mcp_server, "
    "duration_ms, stop_error, config_source, tool_input_sha256, target_path_sha256, "
    "injection_flag, injection_pattern_ids, sensitive_path_flag, sensitive_rule_ids, "
    "settings_path_flag, secret_pattern_ids, ingested_at, "
    "arrayFilter(x -> x != '', ["
    "if(prompt IS NULL, '', 'prompt'), "
    "if(tool_input IS NULL, '', 'tool_input'), "
    "if(tool_response IS NULL, '', 'tool_response'), "
    "if(last_assistant_message IS NULL, '', 'last_assistant_message'), "
    "if(error IS NULL, '', 'error'), "
    "if(error_details IS NULL, '', 'error_details'), "
    "if(reason IS NULL, '', 'reason'), "
    "if(session_title IS NULL, '', 'session_title'), "
    "if(background_tasks IS NULL, '', 'background_tasks'), "
    "if(session_crons IS NULL, '', 'session_crons'), "
    "if(custom_instructions IS NULL, '', 'custom_instructions')"
    "]) AS content_present "
    "FROM hook_events FINAL WHERE ts_parsed >= {since:DateTime64(3, 'UTC')} "
    "AND ts_parsed <= {until:DateTime64(3, 'UTC')}"
)
LOG_SQL: Final[str] = (
    "SELECT Timestamp, LogAttributes, ResourceAttributes FROM otel_logs "
    "WHERE Timestamp >= {since:DateTime64(3, 'UTC')} "
    "AND Timestamp <= {until:DateTime64(3, 'UTC')}"
)
SPAN_SQL: Final[str] = (
    "SELECT TraceId, SpanId, SpanName, Timestamp, Duration, SpanAttributes, "
    "ResourceAttributes FROM otel_traces WHERE Timestamp >= "
    "{since:DateTime64(3, 'UTC')} AND Timestamp <= {until:DateTime64(3, 'UTC')}"
)
LEDGER_SQL: Final[str] = (
    "SELECT event_id, run_key, project, workflow, run_id, line_no, ts, ts_parsed, "
    "level, step, event, node, valid, invalid_reasons, message, detail, ingested_at "
    "FROM ledger_events FINAL WHERE run_key IN ("
    "SELECT DISTINCT run_key FROM ledger_events "
    "WHERE ingested_at >= {since:DateTime64(3, 'UTC')} "
    "OR ts_parsed >= {since:DateTime64(3, 'UTC')})"
)
RECORD_SQL: Final[str] = (
    "SELECT event_id, run_key, project, workflow, run_id, content_sha256, document, "
    "ingested_at, after_run_end FROM run_records FINAL WHERE run_key IN ("
    "SELECT DISTINCT run_key FROM ledger_events "
    "WHERE ingested_at >= {since:DateTime64(3, 'UTC')} "
    "OR ts_parsed >= {since:DateTime64(3, 'UTC')}) "
    "OR ingested_at >= {since:DateTime64(3, 'UTC')}"
)
RUNS_SQL: Final[str] = (
    "SELECT run_key, project, workflow, run_id, status, started_parsed, ended_parsed, "
    "agents_cap, last_event_at, input_tokens, output_tokens, cost_usd, retries, "
    "errors, steps_done FROM runs_index FINAL WHERE status = 'running' "
    "OR last_event_at >= {since:DateTime64(3, 'UTC')} "
    "OR ingested_at >= {since:DateTime64(3, 'UTC')}"
)
SESSIONS_SQL: Final[str] = (
    "SELECT session_id, project, workflow, run_id, run_key, cwd, started_at, ended_at, "
    "last_event_at, input_tokens, output_tokens, cost_usd FROM sessions FINAL "
    "WHERE last_event_at >= {since:DateTime64(3, 'UTC')}"
)
HEALTH_SQL: Final[str] = (
    "SELECT component, check_name, status, value, unit, detail, observed_at "
    "FROM pipeline_health WHERE observed_at >= {since:DateTime64(3, 'UTC')} "
    "AND observed_at <= {until:DateTime64(3, 'UTC')}"
)
TOOL_DAILY_SQL: Final[str] = (
    "SELECT day_start, project, workflow, tool_name, tool_calls FROM agg_tool_daily "
    "FINAL WHERE day_start >= toDate({since:DateTime64(3, 'UTC')})"
)
TRANSCRIPT_SQL: Final[str] = (
    "SELECT event_id FROM transcript_meta WHERE message_content IS NOT NULL "
    "AND ingested_at >= {since:DateTime64(3, 'UTC')} LIMIT 100"
)
WATERMARK_SQL: Final[Mapping[str, str]] = {
    "hook_events": "SELECT toString(max(ingested_at)) FROM hook_events",
    "ledger_events": "SELECT toString(max(ingested_at)) FROM ledger_events",
    "run_records": "SELECT toString(max(ingested_at)) FROM run_records",
    # pipeline_health is not a batch source: its heartbeats, canaries, and
    # seal rows land every few seconds and would run Tier 1 continuously
    # (2026-10-17: 480 runs an hour); DET-09 reads them on the 60 s heartbeat.
    "close:hooks": (
        "SELECT toString(max(ingested_at)) FROM hook_events "
        "WHERE hook_event_name IN ('SubagentStop', 'SessionEnd')"
    ),
    "close:ledger": (
        "SELECT toString(max(ingested_at)) FROM ledger_events WHERE event = 'step_end'"
    ),
}
KNOWN_SQL: Final[str] = (
    "SELECT finding_uid, count, last_seen_time, severity, push_decision, "
    "first_seen_time, acknowledged, acknowledged_at, acknowledged_by "
    "FROM detections FINAL WHERE time >= {since:DateTime64(3, 'UTC')}"
)
PUSHED_SQL: Final[str] = (
    "SELECT time, push_decision, severity, analytic_uid FROM detections FINAL "
    "WHERE time >= {since:DateTime64(3, 'UTC')}"
)
ACK_SQL: Final[str] = (
    "SELECT finding_uid, acknowledged, acknowledged_at, acknowledged_by "
    "FROM detections FINAL WHERE has({uids:Array(String)}, finding_uid)"
)


def _dt(value: Any) -> datetime | None:
    """Return a timezone-aware datetime from a driver value or a string."""
    return parse_ts(value) if value is not None else None


def _str_map(value: Any) -> dict[str, str]:
    """Return a ClickHouse Map as a dict of strings."""
    if not isinstance(value, Mapping):
        return {}
    return {str(k): "" if v is None else str(v) for k, v in value.items()}


def _coerce(row: Mapping[str, Any]) -> dict[str, Any]:
    """Turn stamp strings into datetimes for the driver."""
    return {
        key: (
            parse_ts(value)
            if key in STAMP_COLUMNS and isinstance(value, str)
            else value
        )
        for key, value in row.items()
    }


def _hook_event(row: Mapping[str, Any], _until: datetime) -> HookEvent | None:
    """Return a hook_events row as a HookEvent; None when ts_parsed is unset."""
    stamp = _dt(row["ts_parsed"])
    if stamp is None:
        return None
    return HookEvent(
        event_id=row["event_id"],
        ts=stamp,
        hook_event_name=row["hook_event_name"],
        session_id=row["session_id"],
        prompt_id=row["prompt_id"],
        cwd=row["cwd"],
        permission_mode=row["permission_mode"],
        agent_id=row["agent_id"],
        agent_type=row["agent_type"],
        tool_name=row["tool_name"],
        tool_use_id=row["tool_use_id"],
        mcp_server=row["mcp_server"],
        duration_ms=row["duration_ms"],
        stop_error=row["stop_error"],
        config_source=row["config_source"],
        tool_input_sha256=row["tool_input_sha256"],
        target_path_sha256=row["target_path_sha256"],
        injection_flag=int(row["injection_flag"]),
        injection_pattern_ids=tuple(row["injection_pattern_ids"]),
        sensitive_path_flag=int(row["sensitive_path_flag"]),
        sensitive_rule_ids=tuple(row["sensitive_rule_ids"]),
        settings_path_flag=int(row["settings_path_flag"]),
        secret_pattern_ids=tuple(row["secret_pattern_ids"]),
        content_present=tuple(row["content_present"]),
        ingested_at=_dt(row["ingested_at"]),
    )


def _otel_log(row: Mapping[str, Any], _until: datetime) -> OtelLog | None:
    """Return an otel_logs row as an OtelLog; None without a timestamp."""
    attrs = _str_map(row["LogAttributes"])
    stamp = _dt(row["Timestamp"])
    if stamp is None:
        return None
    session = attrs.get("session.id", "")
    return OtelLog(
        event_id=sha256_hex(
            "otel", session, attrs.get("event.sequence", ""), iso(stamp)
        ),
        ts=stamp,
        event_name=attrs.get("event.name", ""),
        session_id=session,
        attributes=attrs,
        resource=_str_map(row["ResourceAttributes"]),
    )


def _span(row: Mapping[str, Any], _until: datetime) -> Span | None:
    """Return an otel_traces row as a Span; None without a timestamp."""
    attrs = _str_map(row["SpanAttributes"])
    start = _dt(row["Timestamp"])
    if start is None:
        return None
    return Span(
        event_id=sha256_hex("span", str(row["TraceId"]), str(row["SpanId"])),
        name=str(row["SpanName"]),
        start=start,
        end=start + timedelta(microseconds=int(row["Duration"] or 0) / 1000),
        session_id=attrs.get("session.id", ""),
        attributes=attrs,
        resource=_str_map(row["ResourceAttributes"]),
    )


def _ledger_line(row: Mapping[str, Any], _until: datetime) -> LedgerLine:
    """Return a ledger_events row as a LedgerLine."""
    return LedgerLine(
        event_id=row["event_id"],
        run_key=row["run_key"],
        project=row["project"],
        workflow=row["workflow"],
        run_id=row["run_id"],
        line_no=int(row["line_no"]),
        ts=row["ts"],
        ts_parsed=_dt(row["ts_parsed"]),
        level=row["level"],
        step=row["step"],
        event=row["event"],
        node=row["node"],
        valid=bool(row["valid"]),
        invalid_reasons=tuple(row["invalid_reasons"]),
        message=row["message"],
        detail=row["detail"],
        ingested_at=_dt(row["ingested_at"]),
    )


def _run_record(row: Mapping[str, Any], until: datetime) -> RunRecord:
    """Return a run_records row as a RunRecord (ingested_at defaults to until)."""
    return RunRecord(
        event_id=row["event_id"],
        run_key=row["run_key"],
        project=row["project"],
        workflow=row["workflow"],
        run_id=row["run_id"],
        content_sha256=row["content_sha256"],
        document=row["document"],
        ingested_at=_dt(row["ingested_at"]) or until,
        after_run_end=int(row["after_run_end"]),
    )


def _run_info(row: Mapping[str, Any], _until: datetime) -> RunInfo:
    """Return a runs_index row as a RunInfo."""
    return RunInfo(
        run_key=row["run_key"],
        project=row["project"],
        workflow=row["workflow"],
        run_id=row["run_id"],
        status=row["status"],
        started=_dt(row["started_parsed"]),
        ended=_dt(row["ended_parsed"]),
        agents_cap=row["agents_cap"],
        last_event_at=_dt(row["last_event_at"]),
        input_tokens=int(row["input_tokens"]),
        output_tokens=int(row["output_tokens"]),
        cost_usd=float(row["cost_usd"]),
        retries=int(row["retries"]),
        errors=int(row["errors"]),
        steps_done=int(row["steps_done"]),
    )


def _session_info(row: Mapping[str, Any], _until: datetime) -> SessionInfo:
    """Return a sessions row as a SessionInfo."""
    return SessionInfo(
        session_id=row["session_id"],
        project=row["project"],
        workflow=row["workflow"],
        run_id=row["run_id"],
        run_key=row["run_key"],
        cwd=row["cwd"],
        started_at=_dt(row["started_at"]),
        ended_at=_dt(row["ended_at"]),
        last_event_at=_dt(row["last_event_at"]),
        input_tokens=int(row["input_tokens"]),
        output_tokens=int(row["output_tokens"]),
        cost_usd=float(row["cost_usd"]),
    )


def _health_reading(row: Mapping[str, Any], _until: datetime) -> HealthReading | None:
    """Return a pipeline_health row as a HealthReading; None without observed_at."""
    observed = _dt(row["observed_at"])
    if observed is None:
        return None
    return HealthReading(
        component=row["component"],
        check_name=row["check_name"],
        status=row["status"],
        value=row["value"],
        unit=row["unit"],
        detail=row["detail"],
        observed_at=observed,
    )


def _tool_daily(row: Mapping[str, Any], _until: datetime) -> ToolDaily:
    """Return an agg_tool_daily row as a ToolDaily."""
    day = row["day_start"]
    return ToolDaily(
        day=day if isinstance(day, date) else date.fromisoformat(str(day)),
        project=row["project"],
        workflow=row["workflow"],
        tool_name=row["tool_name"],
        tool_calls=int(row["tool_calls"]),
    )


RowBuilder = Callable[[Mapping[str, Any], datetime], object | None]
"""Turn one query row (and the window end) into a model object, or None to skip."""

LOADERS: Final[tuple[tuple[str, str, RowBuilder, str], ...]] = (
    ("hook_events", HOOK_SQL, _hook_event, "hooks"),
    ("otel_logs", LOG_SQL, _otel_log, "logs"),
    ("otel_traces", SPAN_SQL, _span, "spans"),
    ("ledger_events", LEDGER_SQL, _ledger_line, "ledger"),
    ("run_records", RECORD_SQL, _run_record, "run_records"),
    ("runs_index", RUNS_SQL, _run_info, "runs"),
    ("sessions", SESSIONS_SQL, _session_info, "sessions"),
    ("pipeline_health", HEALTH_SQL, _health_reading, "health"),
    ("agg_tool_daily", TOOL_DAILY_SQL, _tool_daily, "tool_daily"),
)
"""(table, query, row builder, Dataset list) in load order."""


def connect(settings: Any) -> Any:
    """Return a ClickHouse client for the writer user of ``settings.store``."""
    driver = importlib.import_module("clickhouse_connect")
    store = settings.store
    secret = Path(store.secrets_dir) / store.writer_user
    password = secret.read_text(encoding="utf-8").strip() if secret.is_file() else ""
    return driver.get_client(**client_kwargs(store, store.writer_user, password))


class ClickHouseStore:
    """The ``DetectStore`` used by the service and the component tests."""

    def __init__(self, client: Any, content: ContentFlags | None = None) -> None:
        """Wrap a connected client; ``content`` mirrors crewdash.yaml content."""
        self.client = client
        self.content = content or ContentFlags()
        self._exists: dict[str, bool] = {}

    def _has(self, table: str) -> bool:
        """Return True when a table exists in the current database."""
        if table not in self._exists:
            result = self.client.query(
                "SELECT count() FROM system.tables "
                "WHERE database = currentDatabase() AND name = {name:String}",
                parameters={"name": table},
            )
            self._exists[table] = bool(result.result_rows and result.result_rows[0][0])
        return self._exists[table]

    def _rows(
        self, table: str, sql: str, params: Mapping[str, Any]
    ) -> list[dict[str, Any]]:
        """Run a read query and return rows as dicts (none when the table is absent)."""
        if not self._has(table):
            return []
        result = self.client.query(sql, parameters=dict(params))
        names = list(result.column_names)
        return [dict(zip(names, row)) for row in result.result_rows]

    def load(self, since: datetime, until: datetime) -> Dataset:
        """Return the dataset of the window [since, until]."""
        params = {"since": since, "until": until}
        ds = Dataset(now=until, content=self.content)
        for table, sql, build, target in LOADERS:
            items: list[Any] = getattr(ds, target)
            for row in self._rows(table, sql, params):
                item = build(row, until)
                if item is not None:
                    items.append(item)
        ds.transcript_content_rows = [
            row["event_id"]
            for row in self._rows("transcript_meta", TRANSCRIPT_SQL, params)
        ]
        return ds

    def watermarks(self) -> dict[str, str]:
        """Return the newest ingested_at per source and per close-event kind."""
        marks: dict[str, str] = {}
        for name, sql in WATERMARK_SQL.items():
            table = (
                name
                if not name.startswith("close:")
                else ("hook_events" if name == "close:hooks" else "ledger_events")
            )
            if self._has(table):
                result = self.client.query(sql)
                marks[name] = (
                    str(result.result_rows[0][0]) if result.result_rows else ""
                )
        if self._has("otel_logs"):
            result = self.client.query("SELECT toString(max(Timestamp)) FROM otel_logs")
            rows = result.result_rows
            marks["otel_logs"] = str(rows[0][0]) if rows else ""
        return marks

    def known_findings(self, since: datetime) -> dict[str, Known]:
        """Return the stored findings written since ``since`` by finding_uid."""
        out: dict[str, Known] = {}
        for row in self._rows("detections", KNOWN_SQL, {"since": since}):
            last = _dt(row["last_seen_time"])
            first = _dt(row["first_seen_time"])
            acked = _dt(row["acknowledged_at"])
            out[row["finding_uid"]] = Known(
                count=int(row["count"]),
                last_seen=iso(last) if last else "",
                severity=SEVERITY_FROM_OCSF.get(str(row["severity"]), "info"),
                push_decision=str(row["push_decision"]),
                first_seen=iso(first) if first else "",
                ack=Acknowledgement(
                    acknowledged=int(row["acknowledged"]),
                    acknowledged_at=iso(acked) if acked else None,
                    acknowledged_by=str(row["acknowledged_by"]),
                ),
            )
        return out

    def acknowledgements(
        self, finding_uids: Sequence[str]
    ) -> dict[str, Acknowledgement]:
        """Return the newest stored acknowledgement of each listed finding.

        The API writes acknowledgements as new row versions; the engine reads
        them here before it rewrites a finding, so they are never overwritten.
        """
        out: dict[str, Acknowledgement] = {}
        if not finding_uids:
            return out
        for row in self._rows("detections", ACK_SQL, {"uids": list(finding_uids)}):
            acked = _dt(row["acknowledged_at"])
            out[str(row["finding_uid"])] = Acknowledgement(
                acknowledged=int(row["acknowledged"]),
                acknowledged_at=iso(acked) if acked else None,
                acknowledged_by=str(row["acknowledged_by"]),
            )
        return out

    def pushed_rows(self, since: datetime) -> list[dict[str, Any]]:
        """Return (time, push_decision, severity, analytic_uid) rows since ``since``."""
        rows = self._rows("detections", PUSHED_SQL, {"since": since})
        for row in rows:
            row["time"] = _dt(row["time"])
            row["severity"] = SEVERITY_FROM_OCSF.get(str(row["severity"]), "info")
        return rows

    def _insert(self, table: str, rows: Sequence[Mapping[str, Any]]) -> None:
        """Insert dict rows into ``table``."""
        if not rows:
            return
        coerced = [_coerce(row) for row in rows]
        names = list(coerced[0])
        self.client.insert(
            table, [[row[n] for n in names] for row in coerced], column_names=names
        )

    def insert_detections(self, rows: Sequence[Mapping[str, Any]]) -> None:
        """Insert detection rows."""
        self._insert("detections", rows)

    def insert_catalog(self, rows: Sequence[Mapping[str, Any]]) -> None:
        """Insert detections_catalog rows."""
        self._insert("detections_catalog", rows)

    def insert_health(self, rows: Sequence[Mapping[str, Any]]) -> None:
        """Insert pipeline_health rows."""
        self._insert("pipeline_health", rows)
