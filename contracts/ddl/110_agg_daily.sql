-- table: agg_daily (source: derived), daily rollup per workflow, agent kind, and
-- model.
-- retention: indefinite (Rollups tier: agg_daily is kept forever)
-- engine: ReplacingMergeTree(ingested_at), recomputed per day from agg_hourly
-- like agg_hourly is from its sources; the partition is a function of the key.
CREATE TABLE IF NOT EXISTS agg_daily
(
    day_start Date,
    project String,
    workflow String,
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
PARTITION BY toYYYYMM(day_start)
ORDER BY (day_start, project, workflow, agent_kind, model)
