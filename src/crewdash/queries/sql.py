"""Every SQL statement of crew-dash's read path, as constant text.

All values reach ClickHouse through server-side query parameters
(``{name:Type}``); no statement is built from strings at run time. Optional
filters use sentinel values (an empty string, 0, or -1 means "no filter").
Aggregate aliases never reuse a column name, so no alias shadows its own input.

Deduplication rules:

* ledger counts use ``uniqExact(event_id)`` (or ``FINAL``), so a replayed line
  never counts twice;
* derived tables (``runs_index``, ``sessions``, ``detections``, ``agg_*``) are
  ReplacingMergeTree and are read with ``FINAL`` or ``argMax`` by version;
* OTel exporter rows are at-least-once: log records deduplicate on
  ``(session.id, event.sequence)`` and spans on ``(TraceId, SpanId)`` before any
  sum. Exporter column names are unverified (see
  contracts/fields.csv).
"""

from __future__ import annotations

from typing import Final

from crewdash.common import columns

RUN_COLUMNS: Final[tuple[str, ...]] = columns.RUNS_INDEX_COLUMNS

RUNS_BY_KEY: Final[str] = (
    "SELECT project, workflow, run_id, run_key, workflow_key, workflow_file,"
    " workflow_title, category, run_number, status, started, started_parsed, ended,"
    " ended_parsed, steps_declared, steps_done, steps_total, agents_launched,"
    " agents_cap, retries, errors, gates_requested, gate_wait_seconds, events_total,"
    " events_invalid, sessions_attributed, input_tokens, output_tokens, cost_usd,"
    " last_event_at, has_run_record, ingested_at"
    " FROM runs_index FINAL WHERE run_key = {run_key:String}"
    " ORDER BY ingested_at DESC LIMIT 1"
)

RUNS_LIST: Final[str] = (
    "SELECT project, workflow, run_id, run_key, workflow_key, workflow_file,"
    " workflow_title, category, run_number, status, started, started_parsed, ended,"
    " ended_parsed, steps_declared, steps_done, steps_total, agents_launched,"
    " agents_cap, retries, errors, gates_requested, gate_wait_seconds, events_total,"
    " events_invalid, sessions_attributed, input_tokens, output_tokens, cost_usd,"
    " last_event_at, has_run_record, ingested_at"
    " FROM runs_index FINAL"
    " WHERE ({project:String} = '' OR project = {project:String})"
    " AND ({workflow:String} = '' OR workflow = {workflow:String})"
    " AND ({workflow_key:String} = '' OR workflow_key = {workflow_key:String})"
    " AND ({status:String} = '' OR status = {status:String})"
    " AND ({since:String} = '' OR ifNull(started_parsed, last_event_at)"
    " >= parseDateTime64BestEffortOrNull({since:String}, 3, 'UTC'))"
    " ORDER BY ifNull(started_parsed, last_event_at) DESC NULLS LAST, run_id DESC"
    " LIMIT {limit:UInt32} OFFSET {offset:UInt32}"
)

WORKFLOWS: Final[str] = (
    "SELECT workflow_key, project, workflow,"
    " argMax(workflow_title, ord) AS w_title, argMax(category, ord) AS w_category,"
    " count() AS w_runs, countIf(status = 'running') AS w_running,"
    " argMax(run_key, ord) AS w_last_run_key, argMax(status, ord) AS w_last_status,"
    " argMax(started, ord) AS w_last_started, max(ord) AS w_last_ord"
    " FROM (SELECT workflow_key, project, workflow, workflow_title, category, status,"
    " run_key, started, coalesce(started_parsed, last_event_at, ingested_at) AS ord"
    " FROM runs_index FINAL)"
    " WHERE ({workflow_key:String} = '' OR workflow_key = {workflow_key:String})"
    " GROUP BY workflow_key, project, workflow"
    " ORDER BY w_last_ord DESC, workflow_key"
)

SESSION_COLUMNS: Final[tuple[str, ...]] = columns.SESSION_COLUMNS

SESSIONS_LIST: Final[str] = (
    "SELECT session_id, project, workflow, run_id, run_key, attribution, cwd,"
    " git_branch, claude_version, main_model, permission_mode, started_at, ended_at,"
    " last_event_at, state, end_reason, agents_launched, agents_open, tool_calls,"
    " tool_failures, permission_denials, api_errors, input_tokens, output_tokens,"
    " cache_read_tokens, cache_creation_tokens, cost_usd, sources, ingested_at"
    " FROM sessions FINAL"
    " WHERE ({session_id:String} = '' OR session_id = {session_id:String})"
    " AND ({state:String} = '' OR state = {state:String})"
    " AND ({run_key:String} = '' OR run_key = {run_key:String})"
    " AND ({attributed:Int8} < 0"
    " OR toInt8(attribution != 'unattributed') = {attributed:Int8})"
    " AND ({since:String} = ''"
    " OR last_event_at >= parseDateTime64BestEffortOrNull({since:String}, 3, 'UTC'))"
    " ORDER BY last_event_at DESC, session_id"
    " LIMIT {limit:UInt32} OFFSET {offset:UInt32}"
)

ACTIVE_COUNTS: Final[str] = (
    "SELECT count() AS a_sessions, sum(agents_open) AS a_agents"
    " FROM sessions FINAL WHERE state = 'active'"
)

TOTALS: Final[str] = (
    "SELECT sum(runs_started) AS t_runs_started, sum(runs_ended) AS t_runs_ended,"
    " sum(steps_done) AS t_steps_done, sum(sessions_started) AS t_sessions_started,"
    " sum(agents_launched) AS t_agents_launched, sum(tool_calls) AS t_tool_calls,"
    " sum(tool_failures) AS t_tool_failures,"
    " sum(permission_denials) AS t_permission_denials,"
    " sum(api_requests) AS t_api_requests, sum(api_errors) AS t_api_errors,"
    " sum(errors) AS t_errors, sum(retries) AS t_retries,"
    " sum(gates_requested) AS t_gates_requested,"
    " sum(gate_wait_seconds) AS t_gate_wait_seconds,"
    " sum(input_tokens) AS t_input_tokens, sum(output_tokens) AS t_output_tokens,"
    " sum(cache_read_tokens) AS t_cache_read_tokens,"
    " sum(cache_creation_tokens) AS t_cache_creation_tokens,"
    " sum(cost_usd) AS t_cost_usd, sum(active_seconds) AS t_active_seconds"
    " FROM agg_hourly FINAL"
    " WHERE hour_start >= parseDateTime64BestEffort({since:String}, 3, 'UTC')"
    " AND hour_start < parseDateTime64BestEffort({until:String}, 3, 'UTC')"
)

TOTALS_BY_MODEL: Final[str] = (
    "SELECT model AS grp,"
    " sum(runs_started) AS t_runs_started, sum(runs_ended) AS t_runs_ended,"
    " sum(steps_done) AS t_steps_done, sum(sessions_started) AS t_sessions_started,"
    " sum(agents_launched) AS t_agents_launched, sum(tool_calls) AS t_tool_calls,"
    " sum(tool_failures) AS t_tool_failures,"
    " sum(permission_denials) AS t_permission_denials,"
    " sum(api_requests) AS t_api_requests, sum(api_errors) AS t_api_errors,"
    " sum(errors) AS t_errors, sum(retries) AS t_retries,"
    " sum(gates_requested) AS t_gates_requested,"
    " sum(gate_wait_seconds) AS t_gate_wait_seconds,"
    " sum(input_tokens) AS t_input_tokens, sum(output_tokens) AS t_output_tokens,"
    " sum(cache_read_tokens) AS t_cache_read_tokens,"
    " sum(cache_creation_tokens) AS t_cache_creation_tokens,"
    " sum(cost_usd) AS t_cost_usd, sum(active_seconds) AS t_active_seconds"
    " FROM agg_hourly FINAL"
    " WHERE hour_start >= parseDateTime64BestEffort({since:String}, 3, 'UTC')"
    " AND hour_start < parseDateTime64BestEffort({until:String}, 3, 'UTC')"
    " GROUP BY model ORDER BY t_input_tokens + t_output_tokens DESC, grp LIMIT 200"
)

TOTALS_BY_AGENT_KIND: Final[str] = (
    "SELECT agent_kind AS grp,"
    " sum(runs_started) AS t_runs_started, sum(runs_ended) AS t_runs_ended,"
    " sum(steps_done) AS t_steps_done, sum(sessions_started) AS t_sessions_started,"
    " sum(agents_launched) AS t_agents_launched, sum(tool_calls) AS t_tool_calls,"
    " sum(tool_failures) AS t_tool_failures,"
    " sum(permission_denials) AS t_permission_denials,"
    " sum(api_requests) AS t_api_requests, sum(api_errors) AS t_api_errors,"
    " sum(errors) AS t_errors, sum(retries) AS t_retries,"
    " sum(gates_requested) AS t_gates_requested,"
    " sum(gate_wait_seconds) AS t_gate_wait_seconds,"
    " sum(input_tokens) AS t_input_tokens, sum(output_tokens) AS t_output_tokens,"
    " sum(cache_read_tokens) AS t_cache_read_tokens,"
    " sum(cache_creation_tokens) AS t_cache_creation_tokens,"
    " sum(cost_usd) AS t_cost_usd, sum(active_seconds) AS t_active_seconds"
    " FROM agg_hourly FINAL"
    " WHERE hour_start >= parseDateTime64BestEffort({since:String}, 3, 'UTC')"
    " AND hour_start < parseDateTime64BestEffort({until:String}, 3, 'UTC')"
    " GROUP BY agent_kind ORDER BY t_input_tokens + t_output_tokens DESC, grp"
    " LIMIT 200"
)

TOTALS_BY_WORKFLOW: Final[str] = (
    "SELECT workflow AS grp,"
    " sum(runs_started) AS t_runs_started, sum(runs_ended) AS t_runs_ended,"
    " sum(steps_done) AS t_steps_done, sum(sessions_started) AS t_sessions_started,"
    " sum(agents_launched) AS t_agents_launched, sum(tool_calls) AS t_tool_calls,"
    " sum(tool_failures) AS t_tool_failures,"
    " sum(permission_denials) AS t_permission_denials,"
    " sum(api_requests) AS t_api_requests, sum(api_errors) AS t_api_errors,"
    " sum(errors) AS t_errors, sum(retries) AS t_retries,"
    " sum(gates_requested) AS t_gates_requested,"
    " sum(gate_wait_seconds) AS t_gate_wait_seconds,"
    " sum(input_tokens) AS t_input_tokens, sum(output_tokens) AS t_output_tokens,"
    " sum(cache_read_tokens) AS t_cache_read_tokens,"
    " sum(cache_creation_tokens) AS t_cache_creation_tokens,"
    " sum(cost_usd) AS t_cost_usd, sum(active_seconds) AS t_active_seconds"
    " FROM agg_hourly FINAL"
    " WHERE hour_start >= parseDateTime64BestEffort({since:String}, 3, 'UTC')"
    " AND hour_start < parseDateTime64BestEffort({until:String}, 3, 'UTC')"
    " GROUP BY workflow ORDER BY t_input_tokens + t_output_tokens DESC, grp LIMIT 500"
)

RUN_DURATIONS: Final[str] = (
    "SELECT countIf(started_parsed IS NOT NULL AND ended_parsed IS NOT NULL) AS d_n,"
    " quantilesExactIf(0.5, 0.95)(toFloat64(dateDiff('millisecond',"
    " assumeNotNull(started_parsed), assumeNotNull(ended_parsed))) / 1000.0,"
    " started_parsed IS NOT NULL AND ended_parsed IS NOT NULL) AS d_q,"
    " sum(ifNull(agents_cap, 0)) AS d_cap_sum"
    " FROM runs_index FINAL"
    " WHERE started_parsed >= parseDateTime64BestEffort({since:String}, 3, 'UTC')"
    " AND started_parsed < parseDateTime64BestEffort({until:String}, 3, 'UTC')"
)

STEP_DURATIONS: Final[str] = (
    "SELECT count() AS d_n,"
    " quantilesExact(0.5, 0.95)(toFloat64(dateDiff('millisecond',"
    " assumeNotNull(s_start), assumeNotNull(s_end))) / 1000.0) AS d_q"
    " FROM (SELECT run_key, step,"
    " minIf(ts_parsed, event = 'step_start') AS s_start,"
    " maxIf(ts_parsed, event = 'step_end') AS s_end"
    " FROM ledger_events WHERE event IN ('step_start', 'step_end')"
    " GROUP BY run_key, step)"
    " WHERE s_start IS NOT NULL AND s_end IS NOT NULL AND s_end >= s_start"
    " AND s_start >= parseDateTime64BestEffort({since:String}, 3, 'UTC')"
    " AND s_start < parseDateTime64BestEffort({until:String}, 3, 'UTC')"
)

LEDGER_EVENTS: Final[str] = (
    "SELECT event_id, line_no, ts, level, step, event, message, detail, node, valid,"
    " invalid_reasons, ts_out_of_order, ingested_at"
    " FROM ledger_events FINAL"
    " WHERE run_key = {run_key:String} AND line_no > {after:UInt64}"
    " ORDER BY line_no, event_id LIMIT {limit:UInt32}"
)

STEP_FACTS: Final[str] = (
    "SELECT step, min(line_no) AS first_line,"
    " minIf(ts_parsed, event = 'step_start') AS started_l,"
    " maxIf(ts_parsed, event = 'step_end') AS ended_l,"
    " min(ts_parsed) AS first_ts, max(ts_parsed) AS last_ts,"
    " uniqExactIf(event_id, event = 'step_end') AS ends,"
    " uniqExactIf(event_id, event = 'retry') AS retries,"
    " uniqExactIf(event_id, event = 'gate_requested') AS gates_requested,"
    " uniqExactIf(event_id, event = 'batch_start') AS batches,"
    " uniqExact(event_id) AS events,"
    " uniqExactIf(event_id, event = 'error' OR level = 'error') AS errors,"
    " groupUniqArrayIf((line_no, node), node != '') AS node_pairs"
    " FROM ledger_events WHERE run_key = {run_key:String} AND step != 'run'"
    " GROUP BY step ORDER BY first_line"
)

GATE_LINES: Final[str] = (
    "SELECT step, event, ts_parsed, detail, line_no FROM ledger_events FINAL"
    " WHERE run_key = {run_key:String}"
    " AND event IN ('gate_requested', 'gate_resolved')"
    " ORDER BY line_no, event_id"
)

ITEM_FACTS: Final[str] = (
    "SELECT uniqExactIf(event_id, event = 'item_complete') AS i_done,"
    " uniqExactIf(event_id, event = 'retry') AS i_retries,"
    " uniqExactIf(tuple(node, JSONExtractRaw(detail, 'queue_idx')),"
    " event = 'item_complete' AND JSONHas(detail, 'queue_idx')) AS i_keyed,"
    " uniqExactIf(event_id,"
    " event = 'item_complete' AND NOT JSONHas(detail, 'queue_idx')) AS i_unkeyed"
    " FROM ledger_events WHERE run_key = {run_key:String}"
)

NODE_BARS: Final[str] = (
    "SELECT node, min(line_no) AS first_line,"
    " argMin(event_id, line_no) AS first_event_id,"
    " min(ts_parsed) AS b_start, max(ts_parsed) AS b_end,"
    " argMax(event, line_no) AS last_event,"
    " uniqExactIf(event_id, event = 'error' OR level = 'error') AS b_errors"
    " FROM ledger_events"
    " WHERE run_key = {run_key:String} AND step = {step:String}"
    " GROUP BY node ORDER BY first_line"
)

RUN_DOCUMENT: Final[str] = (
    "SELECT document FROM run_records WHERE run_key = {run_key:String}"
    " ORDER BY ingested_at DESC, ts_parsed DESC NULLS LAST LIMIT 1"
)

RUN_DECLARED_STEPS: Final[str] = (
    "SELECT JSONExtractRaw(document, 'steps') AS steps FROM run_records"
    " WHERE run_key = {run_key:String}"
    " ORDER BY ingested_at DESC, ts_parsed DESC NULLS LAST LIMIT 1"
)
"""The newest record's ``steps[]`` alone: the step list and the live strips
need no other part of a document that runs to hundreds of kilobytes."""

RUN_HOOK_EVENTS: Final[str] = (
    "SELECT session_id, agent_id, agent_type, tool_name, tool_use_id,"
    " hook_event_name, ts_parsed, duration_ms"
    " FROM hook_events FINAL"
    " WHERE session_id IN (SELECT session_id FROM sessions FINAL"
    " WHERE run_key = {run_key:String})"
    " AND hook_event_name IN ('SubagentStart', 'SubagentStop', 'PreToolUse',"
    " 'PostToolUse', 'PostToolUseFailure', 'PermissionDenied')"
    " AND ts_parsed IS NOT NULL"
    " AND ts_parsed >= parseDateTime64BestEffort({since:String}, 3, 'UTC')"
    " AND ts_parsed <= parseDateTime64BestEffort({until:String}, 3, 'UTC')"
    " ORDER BY ts_parsed, event_id LIMIT 20000"
)

SUBAGENT_EVENTS: Final[str] = (
    "SELECT ts_parsed, hook_event_name, session_id, agent_id FROM hook_events FINAL"
    " WHERE session_id IN (SELECT session_id FROM sessions FINAL"
    " WHERE run_key = {run_key:String})"
    " AND hook_event_name IN ('SubagentStart', 'SubagentStop')"
    " AND ts_parsed IS NOT NULL"
)

AGENT_LINKS: Final[str] = (
    "SELECT session_id, agent_id,"
    " argMax(agent_type, (link_rank, ingested_at)) AS l_agent_type,"
    " argMax(parent_agent_id, (link_rank, ingested_at)) AS l_parent,"
    " argMax(spawn_tool_use_id, (link_rank, ingested_at)) AS l_spawn,"
    " argMax(candidate_tool_use_ids, (link_rank, ingested_at)) AS l_candidates,"
    " argMax(toString(link_method), (link_rank, ingested_at)) AS l_method,"
    " argMax(tuple(spawned_at), (link_rank, ingested_at)).1 AS l_spawned_at,"
    " argMax(evidence_event_ids, (link_rank, ingested_at)) AS l_evidence"
    " FROM agent_links WHERE session_id = {session_id:String}"
    " GROUP BY session_id, agent_id"
)

AGENT_STOPS: Final[str] = (
    "SELECT agent_id, max(ts_parsed) AS stopped_at FROM hook_events"
    " WHERE session_id = {session_id:String} AND hook_event_name = 'SubagentStop'"
    " AND agent_id != '' GROUP BY agent_id"
)

TOOL_CALLS: Final[str] = (
    "SELECT tool_use_id,"
    " anyIf(agent_id, hook_event_name = 'PreToolUse') AS c_pre_agent,"
    " anyIf(agent_id, agent_id != '') AS c_any_agent,"
    " anyIf(tool_name, tool_name != '') AS c_tool_name,"
    " minIf(ts_parsed, hook_event_name = 'PreToolUse') AS c_started,"
    " maxIf(ts_parsed, hook_event_name IN ('PostToolUse', 'PostToolUseFailure',"
    " 'PermissionDenied')) AS c_ended,"
    " maxIf(duration_ms, hook_event_name IN ('PostToolUse', 'PostToolUseFailure',"
    " 'PermissionDenied')) AS c_duration_ms,"
    " countIf(hook_event_name = 'PostToolUse') AS c_ok,"
    " countIf(hook_event_name = 'PostToolUseFailure') AS c_fail,"
    " countIf(hook_event_name = 'PermissionDenied') AS c_denied,"
    " anyIf(tool_input_sha256, tool_input_sha256 != '') AS c_sha,"
    " max(tool_input_bytes) AS c_in_bytes,"
    " max(tool_response_bytes) AS c_out_bytes,"
    " max(injection_flag) AS c_injection, max(sensitive_path_flag) AS c_sensitive"
    " FROM hook_events FINAL"
    " WHERE session_id = {session_id:String} AND tool_use_id != ''"
    " AND hook_event_name IN ('PreToolUse', 'PostToolUse', 'PostToolUseFailure',"
    " 'PermissionDenied')"
    " GROUP BY tool_use_id"
    " ORDER BY c_started ASC NULLS LAST, tool_use_id LIMIT 10000"
)

DETECTION_COLUMNS: Final[tuple[str, ...]] = columns.DETECTION_COLUMNS

DETECTIONS_LIST: Final[str] = (
    "SELECT finding_uid, analytic_uid, analytic_name, finding_title, message, tier,"
    " severity_id, severity, status_id, status, activity_id, class_uid, category_uid,"
    " type_uid, time, first_seen_time, last_seen_time, count, project, workflow,"
    " run_id, run_key, session_id, agent_id, push_decision, evidence_event_ids,"
    " evidence_tables, evidence_params, acknowledged, acknowledged_at,"
    " acknowledged_by, ingested_at"
    " FROM detections FINAL"
    " WHERE ({finding_uid:String} = '' OR finding_uid = {finding_uid:String})"
    " AND ({severity_id:UInt8} = 0 OR severity_id = {severity_id:UInt8})"
    " AND ({status:String} = '' OR status = {status:String})"
    " AND ({analytic_uid:String} = '' OR analytic_uid = {analytic_uid:String})"
    " AND ({acknowledged:Int8} < 0 OR toInt8(acknowledged) = {acknowledged:Int8})"
    " AND ({run_key:String} = '' OR run_key = {run_key:String})"
    " AND ({session_id:String} = '' OR session_id = {session_id:String})"
    " AND ({since:String} = ''"
    " OR time >= parseDateTime64BestEffortOrNull({since:String}, 3, 'UTC'))"
    " ORDER BY time DESC, finding_uid"
    " LIMIT {limit:UInt32} OFFSET {offset:UInt32}"
)

DETECTION_COUNTS: Final[str] = (
    "SELECT severity_id, analytic_uid, analytic_name, count() AS n,"
    " countIf(acknowledged = 0) AS open, countIf(push_decision = 'push') AS pushed,"
    " max(last_seen_time) AS newest"
    " FROM detections FINAL"
    " WHERE ({status:String} = '' OR status = {status:String})"
    " AND ({analytic_uid:String} = '' OR analytic_uid = {analytic_uid:String})"
    " AND ({acknowledged:Int8} < 0 OR toInt8(acknowledged) = {acknowledged:Int8})"
    " AND ({run_key:String} = '' OR run_key = {run_key:String})"
    " AND ({session_id:String} = '' OR session_id = {session_id:String})"
    " AND ({since:String} = ''"
    " OR time >= parseDateTime64BestEffortOrNull({since:String}, 3, 'UTC'))"
    " GROUP BY severity_id, analytic_uid, analytic_name"
    " ORDER BY severity_id DESC, n DESC, analytic_uid"
)
"""Counts behind ``detection_summary``: the list's filters without a page."""

ACKNOWLEDGE: Final[str] = (
    "INSERT INTO detections (finding_uid, analytic_uid, analytic_name, finding_title,"
    " message, tier, severity_id, severity, status_id, status, activity_id,"
    " class_uid, category_uid, type_uid, time, first_seen_time, last_seen_time,"
    " count, project, workflow, run_id, run_key, session_id, agent_id, push_decision,"
    " evidence_event_ids, evidence_tables, evidence_params, acknowledged,"
    " acknowledged_at, acknowledged_by, ingested_at)"
    " SELECT finding_uid, analytic_uid, analytic_name, finding_title, message, tier,"
    " severity_id, severity, status_id, status, activity_id, class_uid,"
    " category_uid, type_uid, time, first_seen_time, last_seen_time, count, project,"
    " workflow, run_id, run_key, session_id, agent_id, push_decision,"
    " evidence_event_ids, evidence_tables, evidence_params, 1,"
    " parseDateTime64BestEffort({at:String}, 3, 'UTC'), {by:String},"
    " greatest(parseDateTime64BestEffort({at:String}, 3, 'UTC'),"
    " ingested_at + toIntervalMillisecond(1))"
    " FROM detections FINAL"
    " WHERE finding_uid = {finding_uid:String} AND acknowledged = 0"
)

CATALOG: Final[str] = (
    "SELECT analytic_uid, title, tier, severity, severity_id, rule_status,"
    " schedule_kind, every_seconds, inputs, params, refs, budget_route, max_per_day,"
    " rule_sha256, ingested_at FROM detections_catalog FINAL ORDER BY analytic_uid"
)

HEALTH_LATEST: Final[str] = (
    "SELECT component, check_name,"
    " argMax(status, observed_at) AS h_status,"
    " argMax(tuple(value), observed_at).1 AS h_value,"
    " argMax(unit, observed_at) AS h_unit,"
    " argMax(detail, observed_at) AS h_detail,"
    " max(observed_at) AS h_observed_at"
    " FROM pipeline_health"
    " WHERE observed_at >= now64(3) - INTERVAL 7 DAY"
    " GROUP BY component, check_name ORDER BY component, check_name"
)

CANARY_LATEST: Final[str] = (
    "SELECT observed_at, ingested_at, value FROM pipeline_health"
    " WHERE component = 'canary' AND check_name = 'e2e'"
    " ORDER BY observed_at DESC LIMIT 1"
)

LAST_SEAL: Final[str] = (
    "SELECT max(observed_at) AS s_last, count() AS s_n FROM pipeline_health"
    " WHERE component = 'sealer' AND check_name = 'seal' AND status IN ('ok', 'warn')"
)

VALIDATION_FAILURES: Final[str] = (
    "SELECT uniqExactIf(event_id, valid = 0) AS v_failed FROM ledger_events"
    " WHERE ingested_at >= now64(3) - INTERVAL 24 HOUR"
)

STREAM_DETECTIONS: Final[str] = (
    "SELECT finding_uid, analytic_uid, analytic_name, finding_title, message, tier,"
    " severity_id, severity, status_id, status, activity_id, class_uid, category_uid,"
    " type_uid, time, first_seen_time, last_seen_time, count, project, workflow,"
    " run_id, run_key, session_id, agent_id, push_decision, evidence_event_ids,"
    " evidence_tables, evidence_params, acknowledged, acknowledged_at,"
    " acknowledged_by, ingested_at, toUnixTimestamp64Milli(ingested_at) AS c_ms"
    " FROM detections"
    " WHERE ingested_at >= fromUnixTimestamp64Milli({after_ms:Int64}, 'UTC')"
    " ORDER BY ingested_at, finding_uid LIMIT {limit:UInt32}"
)

STREAM_RUNS: Final[str] = (
    "SELECT project, workflow, run_id, run_key, workflow_key, workflow_file,"
    " workflow_title, category, run_number, status, started, started_parsed, ended,"
    " ended_parsed, steps_declared, steps_done, steps_total, agents_launched,"
    " agents_cap, retries, errors, gates_requested, gate_wait_seconds, events_total,"
    " events_invalid, sessions_attributed, input_tokens, output_tokens, cost_usd,"
    " last_event_at, has_run_record, ingested_at,"
    " toUnixTimestamp64Milli(ingested_at) AS c_ms"
    " FROM runs_index"
    " WHERE ingested_at >= fromUnixTimestamp64Milli({after_ms:Int64}, 'UTC')"
    " ORDER BY ingested_at, run_key LIMIT {limit:UInt32}"
)

STREAM_SESSIONS: Final[str] = (
    "SELECT session_id, project, workflow, run_id, run_key, attribution, cwd,"
    " git_branch, claude_version, main_model, permission_mode, started_at, ended_at,"
    " last_event_at, state, end_reason, agents_launched, agents_open, tool_calls,"
    " tool_failures, permission_denials, api_errors, input_tokens, output_tokens,"
    " cache_read_tokens, cache_creation_tokens, cost_usd, sources, ingested_at,"
    " toUnixTimestamp64Milli(ingested_at) AS c_ms"
    " FROM sessions"
    " WHERE ingested_at >= fromUnixTimestamp64Milli({after_ms:Int64}, 'UTC')"
    " ORDER BY ingested_at, session_id LIMIT {limit:UInt32}"
)

STREAM_HEALTH: Final[str] = (
    "SELECT component, check_name, status, value, unit, detail, observed_at,"
    " ingested_at, toUnixTimestamp64Milli(ingested_at) AS c_ms"
    " FROM pipeline_health"
    " WHERE ingested_at >= fromUnixTimestamp64Milli({after_ms:Int64}, 'UTC')"
    " AND NOT (component = 'canary' AND check_name = 'e2e')"
    " ORDER BY ingested_at, component, check_name, observed_at LIMIT {limit:UInt32}"
)

STREAM_CANARY: Final[str] = (
    "SELECT component, check_name, status, value, unit, detail, observed_at,"
    " ingested_at, toUnixTimestamp64Milli(ingested_at) AS c_ms"
    " FROM pipeline_health"
    " WHERE ingested_at >= fromUnixTimestamp64Milli({after_ms:Int64}, 'UTC')"
    " AND component = 'canary' AND check_name = 'e2e'"
    " ORDER BY ingested_at, component, check_name, observed_at LIMIT {limit:UInt32}"
)

OTEL_LOG_USAGE: Final[str] = (
    "SELECT count() AS u_api_requests,"
    " sum(toUInt64OrZero(attrs['input_tokens'])"
    " + toUInt64OrZero(attrs['cache_read_tokens'])"
    " + toUInt64OrZero(attrs['cache_creation_tokens'])) AS u_input_tokens,"
    " sum(toUInt64OrZero(attrs['output_tokens'])) AS u_output_tokens,"
    " sum(toUInt64OrZero(attrs['cache_read_tokens'])) AS u_cache_read_tokens,"
    " sum(toUInt64OrZero(attrs['cache_creation_tokens'])) AS u_cache_creation_tokens,"
    " sum(toFloat64OrZero(attrs['cost_usd'])) AS u_cost_usd"
    " FROM (SELECT any(LogAttributes) AS attrs FROM otel_logs"
    " WHERE LogAttributes['event.name'] = 'api_request'"
    " AND ({session_id:String} = ''"
    " OR LogAttributes['session.id'] = {session_id:String})"
    " AND Timestamp >= parseDateTime64BestEffort({since:String}, 9, 'UTC')"
    " AND Timestamp < parseDateTime64BestEffort({until:String}, 9, 'UTC')"
    " GROUP BY LogAttributes['session.id'], LogAttributes['event.sequence'])"
)

OTEL_SPAN_USAGE: Final[str] = (
    "SELECT count() AS u_llm_requests,"
    " sum(toUInt64OrZero(attrs['input_tokens'])"
    " + toUInt64OrZero(attrs['cache_read_tokens'])"
    " + toUInt64OrZero(attrs['cache_creation_tokens'])) AS u_input_tokens,"
    " sum(toUInt64OrZero(attrs['output_tokens'])) AS u_output_tokens,"
    " sum(toUInt64OrZero(attrs['cache_read_tokens'])) AS u_cache_read_tokens,"
    " sum(toUInt64OrZero(attrs['cache_creation_tokens'])) AS u_cache_creation_tokens"
    " FROM (SELECT any(SpanAttributes) AS attrs FROM otel_traces"
    " WHERE SpanName = 'claude_code.llm_request'"
    " AND ({session_id:String} = ''"
    " OR SpanAttributes['session.id'] = {session_id:String})"
    " AND Timestamp >= parseDateTime64BestEffort({since:String}, 9, 'UTC')"
    " AND Timestamp < parseDateTime64BestEffort({until:String}, 9, 'UTC')"
    " GROUP BY TraceId, SpanId)"
)
