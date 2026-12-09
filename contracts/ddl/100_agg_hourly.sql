-- table: agg_hourly (source: derived), hourly rollup per session, agent,
-- workflow, and model.
-- retention: 400 days (Rollups tier; crewdash.yaml retention.rollup_hourly_days)
-- engine: ReplacingMergeTree(ingested_at). The store's rollup views
-- recompute a whole hour from deduplicated sources (uniqExact(event_id) or
-- FINAL; OTel on (TraceId, SpanId) or (session.id, event.sequence)), so re-running
-- an hour replaces it instead of double counting. The partition is a function of
-- the sorting key, so replacement works across merges.
-- agent_id is '' for the main agent and for rows with no agent; agent_kind is
-- main | subagent | auxiliary (Claude Code query_source) or none.
CREATE TABLE IF NOT EXISTS agg_hourly
(
    hour_start DateTime('UTC'),
    project String,
    workflow String,
    run_id String,
    session_id String,
    agent_id String,
    agent_kind LowCardinality(String),
    model LowCardinality(String),
    ledger_events UInt64,
    runs_started UInt64,
    runs_ended UInt64,
    steps_done UInt64,
    gates_requested UInt64,
    gate_wait_seconds Float64,
    retries UInt64,
    errors UInt64,
    sessions_started UInt64,
    agents_launched UInt64,
    hook_events UInt64,
    tool_calls UInt64,
    tool_failures UInt64,
    permission_denials UInt64,
    api_requests UInt64,
    api_errors UInt64,
    input_tokens UInt64,
    output_tokens UInt64,
    cache_read_tokens UInt64,
    cache_creation_tokens UInt64,
    cost_usd Float64,
    active_seconds Float64,
    ingested_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(ingested_at)
PARTITION BY toYYYYMM(hour_start)
ORDER BY (hour_start, project, workflow, run_id, session_id, agent_id, agent_kind, model)
TTL hour_start + INTERVAL 400 DAY
