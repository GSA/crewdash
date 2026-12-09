-- table: hook_events (source: hook), one row per spool/hooks line written by
-- the intake service (contracts/hook_spool.schema.json).
-- retention: 30 days (Hot tier; crewdash.yaml retention.hot_days; the store
-- applies a changed value with ALTER TABLE ... MODIFY TTL)
-- content: prompt, tool_input, tool_response, last_assistant_message, error,
-- error_details, reason, session_title, background_tasks, session_crons, and
-- custom_instructions stay NULL unless crewdash.yaml content.hooks is true;
-- their _sha256 and _bytes twins are always written.
-- vocabulary fields: SessionEnd reason and StopFailure error are documented
-- enumerations; intake copies them to end_reason and stop_error only when the
-- value is in the documented vocabulary ('' otherwise) and hashes the raw field
-- like any other content field.
-- paths (cwd, transcript_path, agent_transcript_path, scratchpad_dir,
-- config_file_path) are meta: they stay in the local store and never reach a
-- committed file.
-- engine: ReplacingMergeTree on event_id; session_id is part of the line that
-- event_id hashes. No PARTITION BY, as in the ledger tables.
-- insert deduplication:
-- ingest sends a deterministic insert_deduplication_token with every batch (a
-- hash of the batch's event ids), which a non-replicated MergeTree ignores
-- unless non_replicated_deduplication_window is above 0. The window keeps the
-- hashes of the last 1000 insert blocks, so a batch retried after a timeout
-- whose first insert had landed is not stored twice. Only the append-only
-- source tables (ledger_events, hook_events, transcript_meta) set it: their
-- event_id is derived from content, so a repeated token is a true duplicate.
-- Versioned tables keep the default 0, where a dropped block could be a real
-- new version.
CREATE TABLE IF NOT EXISTS hook_events
(
    event_id String,
    source LowCardinality(String) DEFAULT 'hook',
    spool_file String,
    line_no UInt64,
    ts String,
    ts_parsed Nullable(DateTime64(3, 'UTC')),
    hook_event_name LowCardinality(String),
    session_id String,
    prompt_id String,
    transcript_path String,
    cwd String,
    scratchpad_dir String,
    permission_mode LowCardinality(String),
    effort LowCardinality(String),
    agent_id String,
    agent_type String,
    tool_name String,
    tool_use_id String,
    mcp_server String,
    duration_ms Nullable(UInt64),
    is_interrupt Nullable(UInt8),
    model LowCardinality(String),
    session_source LowCardinality(String),
    end_reason LowCardinality(String),
    stop_error LowCardinality(String),
    compact_trigger LowCardinality(String),
    config_source LowCardinality(String),
    config_file_path String,
    stop_hook_active Nullable(UInt8),
    agent_transcript_path String,
    prompt Nullable(String) DEFAULT NULL,
    prompt_sha256 String,
    prompt_bytes UInt32,
    tool_input Nullable(String) DEFAULT NULL,
    tool_input_sha256 String,
    tool_input_bytes UInt32,
    tool_response Nullable(String) DEFAULT NULL,
    tool_response_sha256 String,
    tool_response_bytes UInt32,
    last_assistant_message Nullable(String) DEFAULT NULL,
    last_assistant_message_sha256 String,
    last_assistant_message_bytes UInt32,
    error Nullable(String) DEFAULT NULL,
    error_sha256 String,
    error_bytes UInt32,
    error_details Nullable(String) DEFAULT NULL,
    error_details_sha256 String,
    error_details_bytes UInt32,
    reason Nullable(String) DEFAULT NULL,
    reason_sha256 String,
    reason_bytes UInt32,
    session_title Nullable(String) DEFAULT NULL,
    session_title_sha256 String,
    session_title_bytes UInt32,
    background_tasks Nullable(String) DEFAULT NULL,
    background_tasks_sha256 String,
    background_tasks_bytes UInt32,
    session_crons Nullable(String) DEFAULT NULL,
    session_crons_sha256 String,
    session_crons_bytes UInt32,
    custom_instructions Nullable(String) DEFAULT NULL,
    custom_instructions_sha256 String,
    custom_instructions_bytes UInt32,
    target_path_sha256 String,
    injection_flag UInt8,
    injection_pattern_ids Array(String),
    sensitive_path_flag UInt8,
    sensitive_rule_ids Array(String),
    settings_path_flag UInt8,
    secret_pattern_ids Array(String),
    body_bytes UInt32,
    truncated UInt8,
    unknown_keys Array(String),
    ingested_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree
ORDER BY (session_id, event_id)
TTL toDateTime(ingested_at) + INTERVAL 30 DAY
SETTINGS non_replicated_deduplication_window = 1000
