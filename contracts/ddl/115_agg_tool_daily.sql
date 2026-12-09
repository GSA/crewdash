-- table: agg_tool_daily (source: derived), daily tool-call counts per workflow and
-- tool name, so DET-23 (tool-mix drift over 5 weeks) reads rollups
-- instead of 30-day hot hook events.
-- retention: indefinite (Rollups tier, like agg_daily)
-- engine: ReplacingMergeTree(ingested_at), recomputed per day from hook_events
-- like agg_daily is from agg_hourly; the partition is a function of the key.
CREATE TABLE IF NOT EXISTS agg_tool_daily
(
    day_start Date,
    project String,
    workflow String,
    tool_name LowCardinality(String),
    tool_calls UInt64,
    tool_failures UInt64,
    ingested_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(ingested_at)
PARTITION BY toYYYYMM(day_start)
ORDER BY (day_start, project, workflow, tool_name);
