"""Static queries the derived-table refresher runs (``crewdash.ingest.derived``).

No identifier is formatted in at run time: every value travels as a server-side
parameter. Each ``*_FIELDS`` tuple names the columns of the query beside it, in
order. The ``otel_logs`` column names follow the collector's ClickHouse exporter
and are unverified here (``contracts/fields.csv``). ``crewdash.ingest.derived``
re-exports every name.
"""

from __future__ import annotations

from typing import Final

LEDGER_FIELDS: Final[tuple[str, ...]] = (
    "event_id",
    "run_key",
    "project",
    "workflow",
    "run_id",
    "line_no",
    "ts",
    "ts_parsed",
    "step",
    "event",
    "valid",
    "detail",
)
Q_LEDGER: Final[str] = (
    "SELECT event_id, run_key, project, workflow, run_id, line_no, ts, ts_parsed, "
    "step, event, valid, detail FROM ledger_events "
    "WHERE has({keys:Array(String)}, run_key)"
)
RECORD_FIELDS: Final[tuple[str, ...]] = (
    "run_key",
    "project",
    "workflow",
    "run_id",
    "document",
    "ts_parsed",
    "ingested_at",
)
Q_RECORDS: Final[str] = (
    "SELECT run_key, project, workflow, run_id, document, ts_parsed, ingested_at "
    "FROM run_records WHERE has({keys:Array(String)}, run_key)"
)
WINDOW_FIELDS: Final[tuple[str, ...]] = (
    "project",
    "workflow",
    "run_id",
    "run_key",
    "started_parsed",
    "ended_parsed",
)
Q_RUN_WINDOWS: Final[str] = (
    "SELECT project, workflow, run_id, run_key, started_parsed, ended_parsed "
    "FROM runs_index FINAL"
)
Q_RUNS_CURRENT: Final[str] = (
    "SELECT project, workflow, run_id, run_key, workflow_key, workflow_file, "
    "workflow_title, category, run_number, status, started, started_parsed, ended, "
    "ended_parsed, steps_declared, steps_done, steps_total, agents_launched, "
    "agents_cap, retries, errors, gates_requested, gate_wait_seconds, events_total, "
    "events_invalid, sessions_attributed, input_tokens, output_tokens, cost_usd, "
    "last_event_at, has_run_record FROM runs_index FINAL "
    "WHERE has({keys:Array(String)}, run_key)"
)
Q_SESSIONS_CURRENT: Final[str] = (
    "SELECT session_id, project, workflow, run_id, run_key, attribution, cwd, "
    "git_branch, claude_version, main_model, permission_mode, started_at, ended_at, "
    "last_event_at, state, end_reason, agents_launched, agents_open, tool_calls, "
    "tool_failures, permission_denials, api_errors, input_tokens, output_tokens, "
    "cache_read_tokens, cache_creation_tokens, cost_usd, sources FROM sessions FINAL "
    "WHERE has({keys:Array(String)}, session_id)"
)
TOTAL_FIELDS: Final[tuple[str, ...]] = (
    "session_id",
    "run_key",
    "input_tokens",
    "output_tokens",
    "cost_usd",
    "agents_launched",
)
Q_SESSIONS_BY_RUN: Final[str] = (
    "SELECT session_id, run_key, input_tokens, output_tokens, cost_usd, "
    "agents_launched FROM sessions FINAL WHERE has({keys:Array(String)}, run_key)"
)
HOOK_FIELDS: Final[tuple[str, ...]] = (
    "event_id",
    "session_id",
    "hook_event_name",
    "ts_parsed",
    "cwd",
    "permission_mode",
    "agent_id",
    "model",
    "end_reason",
)
Q_HOOKS: Final[str] = (
    "SELECT event_id, session_id, hook_event_name, ts_parsed, cwd, permission_mode, "
    "agent_id, model, end_reason FROM hook_events "
    "WHERE has({keys:Array(String)}, session_id)"
)
# The four transcript queries read ``transcript_meta FINAL`` (deduplicated on
# event_id) for the keyed sessions and reduce the lines the way
# ``crewdash.ingest.transcript_facts.facts_from_rows`` does; "newest" and
# "first" follow its order, (parsed time or the epoch, event_id). Each is
# spelled out in full: composing them from a shared fragment would be string
# formatting of SQL.
TRANSCRIPT_FACT_FIELDS: Final[tuple[str, ...]] = (
    "session_id",
    "rows",
    "first_ts",
    "last_ts",
    "claude_version",
    "git_branch",
    "file_agents",
)
Q_TRANSCRIPT_FACTS: Final[str] = (
    "SELECT session_id, count(), min(ts_parsed), max(ts_parsed), "
    "argMaxIf(claude_version, "
    "(coalesce(ts_parsed, toDateTime64(0, 3, 'UTC')), event_id), "
    "claude_version != ''), argMaxIf(git_branch, "
    "(coalesce(ts_parsed, toDateTime64(0, 3, 'UTC')), event_id), git_branch != ''), "
    "groupUniqArrayIf(agent_id, is_subagent_file = 1 AND agent_id != '') "
    "FROM transcript_meta FINAL WHERE has({keys:Array(String)}, session_id) "
    "GROUP BY session_id"
)
TRANSCRIPT_USAGE_FIELDS: Final[tuple[str, ...]] = (
    "session_id",
    "input_tokens",
    "output_tokens",
    "cache_read",
    "cache_creation",
    "seen",
)
Q_TRANSCRIPT_USAGE: Final[str] = (
    "SELECT session_id, sum(i), sum(o), sum(cr), sum(cc), "
    "toUInt8(sum(i + o + cr + cc) > 0) FROM ("
    "SELECT session_id, source_path, "
    "if(request_id = '', concat('line:', event_id), request_id) AS req, "
    "max(input_tokens) AS i, max(output_tokens) AS o, "
    "max(cache_read_input_tokens) AS cr, max(cache_creation_input_tokens) AS cc "
    "FROM transcript_meta FINAL WHERE has({keys:Array(String)}, session_id) "
    "AND line_type = 'assistant' GROUP BY session_id, source_path, req) "
    "GROUP BY session_id"
)
"""Usage once per response: the lines of one requestId (or one line without)
in one file are a response, and the largest value of each count stands."""
TRANSCRIPT_CWD_FIELDS: Final[tuple[str, ...]] = (
    "session_id",
    "cwd",
    "first_ts",
    "event_id",
)
Q_TRANSCRIPT_CWDS: Final[str] = (
    "SELECT session_id, cwd, "
    "argMin(ts_parsed, (coalesce(ts_parsed, toDateTime64(0, 3, 'UTC')), event_id)), "
    "argMin(event_id, (coalesce(ts_parsed, toDateTime64(0, 3, 'UTC')), event_id)) "
    "FROM transcript_meta FINAL WHERE has({keys:Array(String)}, session_id) "
    "AND cwd != '' GROUP BY session_id, cwd"
)
TRANSCRIPT_MODEL_FIELDS: Final[tuple[str, ...]] = ("session_id", "model", "responses")
Q_TRANSCRIPT_MODELS: Final[str] = (
    "SELECT session_id, model, count() FROM ("
    "SELECT DISTINCT session_id, model, if(request_id = '', event_id, request_id) "
    "FROM transcript_meta FINAL WHERE has({keys:Array(String)}, session_id) "
    "AND is_subagent_file = 0 AND line_type = 'assistant' AND model != '') "
    "GROUP BY session_id, model"
)
"""Responses per model on the main agent's own transcript file."""
Q_UNATTRIBUTED: Final[str] = (
    "SELECT session_id FROM sessions FINAL WHERE attribution = 'unattributed' "
    "AND last_event_at >= {since:DateTime64(3, 'UTC')}"
)
Q_UNDERIVED_RUNS: Final[str] = (
    "SELECT s.run_key FROM (SELECT run_key, max(ingested_at) AS source_at FROM ("
    "SELECT run_key, ingested_at FROM ledger_events "
    "WHERE ingested_at >= {since:DateTime64(3, 'UTC')} "
    "UNION ALL SELECT run_key, ingested_at FROM run_records "
    "WHERE ingested_at >= {since:DateTime64(3, 'UTC')}) "
    "WHERE run_key != '' GROUP BY run_key) AS s "
    "LEFT JOIN (SELECT run_key, max(ingested_at) AS derived_at FROM runs_index "
    "GROUP BY run_key) AS d ON s.run_key = d.run_key "
    "WHERE s.source_at > coalesce(d.derived_at, toDateTime64(0, 3, 'UTC'))"
)
"""Runs with source rows stored since ``since`` and no derived row after them."""
Q_UNDERIVED_SESSIONS: Final[str] = (
    "SELECT s.session_id FROM (SELECT session_id, max(ingested_at) AS source_at "
    "FROM (SELECT session_id, ingested_at FROM hook_events "
    "WHERE ingested_at >= {since:DateTime64(3, 'UTC')} "
    "UNION ALL SELECT session_id, ingested_at FROM transcript_meta "
    "WHERE ingested_at >= {since:DateTime64(3, 'UTC')}) "
    "WHERE session_id != '' GROUP BY session_id) AS s "
    "LEFT JOIN (SELECT session_id, max(ingested_at) AS derived_at FROM sessions "
    "GROUP BY session_id) AS d ON s.session_id = d.session_id "
    "WHERE s.source_at > coalesce(d.derived_at, toDateTime64(0, 3, 'UTC'))"
)
"""Sessions with source rows stored since ``since`` and no derived row after them."""
Q_STALE_ACTIVE: Final[str] = (
    "SELECT session_id FROM sessions FINAL WHERE state = 'active' "
    "AND last_event_at < {cutoff:DateTime64(3, 'UTC')}"
)
Q_OTEL_EXISTS: Final[str] = (
    "SELECT count() FROM system.tables "
    "WHERE database = currentDatabase() AND name = 'otel_logs'"
)
Q_OTEL_RECENT: Final[str] = (
    "SELECT DISTINCT LogAttributes['session.id'] FROM otel_logs "
    "WHERE Timestamp >= {since:DateTime64(9)} AND LogAttributes['session.id'] != ''"
)
OTEL_FIELDS: Final[tuple[str, ...]] = (
    "session_id",
    "api_errors",
    "rejects",
    "api_requests",
    "cost_usd",
    "input_tokens",
    "output_tokens",
    "cache_read",
    "cache_creation",
    "version",
    "run_id",
    "workflow",
    "project",
    "first_ts",
    "last_ts",
    "session_tag",
)
Q_OTEL_SESSIONS: Final[str] = (
    "SELECT sid, countIf(name = 'api_error'), "
    "countIf(name = 'tool_decision' AND decision = 'reject'), "
    "countIf(name = 'api_request'), sumIf(cost, name = 'api_request'), "
    "sumIf(input, name = 'api_request'), sumIf(output, name = 'api_request'), "
    "sumIf(cache_read, name = 'api_request'), "
    "sumIf(cache_creation, name = 'api_request'), "
    "argMaxIf(version, ts, version != ''), argMaxIf(run_id, ts, run_id != ''), "
    "argMaxIf(workflow, ts, run_id != ''), argMaxIf(project, ts, run_id != ''), "
    "min(ts), max(ts), argMaxIf(tag, ts, tag != '') FROM ("
    "SELECT LogAttributes['session.id'] AS sid, "
    "if(LogAttributes['event.sequence'] = '', "
    "concat(toString(Timestamp), LogAttributes['event.name']), "
    "LogAttributes['event.sequence']) AS seq, "
    "any(LogAttributes['event.name']) AS name, "
    "any(LogAttributes['decision']) AS decision, "
    "any(toFloat64OrZero(LogAttributes['cost_usd'])) AS cost, "
    "any(toUInt64OrZero(LogAttributes['input_tokens'])) AS input, "
    "any(toUInt64OrZero(LogAttributes['output_tokens'])) AS output, "
    "any(toUInt64OrZero(LogAttributes['cache_read_tokens'])) AS cache_read, "
    "any(toUInt64OrZero(LogAttributes['cache_creation_tokens'])) AS cache_creation, "
    "any(ResourceAttributes['service.version']) AS version, "
    "any(ResourceAttributes['crew.run.id']) AS run_id, "
    "any(ResourceAttributes['crew.workflow']) AS workflow, "
    "any(ResourceAttributes['crew.project']) AS project, "
    "any(ResourceAttributes['crew.session.tag']) AS tag, "
    "max(Timestamp) AS ts FROM otel_logs "
    "WHERE has({keys:Array(String)}, LogAttributes['session.id']) "
    "GROUP BY sid, seq) GROUP BY sid"
)
