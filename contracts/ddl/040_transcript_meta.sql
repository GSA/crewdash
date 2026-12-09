-- table: transcript_meta (source: transcript), one row per transcript line:
-- metadata only, never message.content unless content.transcripts is true.
-- retention: 30 days (Hot tier; crewdash.yaml retention.hot_days; the store
-- applies a changed value with ALTER TABLE ... MODIFY TTL)
-- content: message_content stays NULL unless crewdash.yaml content.transcripts
-- is true; message_content_sha256 and message_content_bytes are always written.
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
CREATE TABLE IF NOT EXISTS transcript_meta
(
    event_id String,
    source LowCardinality(String) DEFAULT 'transcript',
    source_path String,
    line_no UInt64,
    byte_offset UInt64,
    ts String,
    ts_parsed Nullable(DateTime64(3, 'UTC')),
    line_type LowCardinality(String),
    session_id String,
    agent_id String,
    parent_session_id String,
    parent_last_uuid String,
    is_sidechain UInt8,
    entry_uuid String,
    parent_entry_uuid String,
    request_id String,
    claude_version String,
    cwd String,
    git_branch String,
    model LowCardinality(String),
    stop_reason LowCardinality(String),
    input_tokens UInt64,
    output_tokens UInt64,
    cache_read_input_tokens UInt64,
    cache_creation_input_tokens UInt64,
    input_tokens_total UInt64,
    tool_names Array(String),
    tool_use_ids Array(String),
    message_content Nullable(String) DEFAULT NULL,
    message_content_sha256 String,
    message_content_bytes UInt32,
    is_subagent_file UInt8,
    ingested_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree
ORDER BY (session_id, event_id)
TTL toDateTime(ingested_at) + INTERVAL 30 DAY
SETTINGS non_replicated_deduplication_window = 1000
