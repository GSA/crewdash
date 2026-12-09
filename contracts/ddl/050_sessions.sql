-- table: sessions (source: derived), one row per Claude Code session, rebuilt by
-- ingest from hook events, transcript metadata, and OTel records.
-- retention: 400 days (Rollups tier, as agg_hourly: crewdash.yaml
-- retention.rollup_hourly_days). The Architecture's retention table does not
-- list this table; it is a per-session rollup of hot data, so it takes the
-- agg_hourly tier.
-- engine: ReplacingMergeTree(ingested_at): the newest version of a session wins.
-- attribution: resource (crewdash claude --run resource attributes), declared
-- (crewdash run open inside the session; added by 130_sessions_declared.sql),
-- cwd_window (cwd under the project folder and time inside the run window), or
-- unattributed.
CREATE TABLE IF NOT EXISTS sessions
(
    session_id String,
    project String,
    workflow String,
    run_id String,
    run_key String,
    attribution LowCardinality(String),
    cwd String,
    git_branch String,
    claude_version String,
    main_model LowCardinality(String),
    permission_mode LowCardinality(String),
    started_at Nullable(DateTime64(3, 'UTC')),
    ended_at Nullable(DateTime64(3, 'UTC')),
    last_event_at DateTime64(3, 'UTC'),
    state LowCardinality(String),
    end_reason LowCardinality(String),
    agents_launched UInt32,
    agents_open UInt32,
    tool_calls UInt32,
    tool_failures UInt32,
    permission_denials UInt32,
    api_errors UInt32,
    input_tokens UInt64,
    output_tokens UInt64,
    cache_read_tokens UInt64,
    cache_creation_tokens UInt64,
    cost_usd Float64,
    sources Array(String),
    ingested_at DateTime64(3, 'UTC'),
    CONSTRAINT attribution_known CHECK attribution IN ('resource', 'cwd_window', 'unattributed'),
    CONSTRAINT state_known CHECK state IN ('active', 'idle', 'ended')
)
ENGINE = ReplacingMergeTree(ingested_at)
ORDER BY session_id
TTL toDateTime(ingested_at) + INTERVAL 400 DAY
