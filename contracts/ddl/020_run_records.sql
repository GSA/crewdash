-- table: run_records (source: runrecord), one snapshot of data/run.json each
-- time its content hash changes.
-- retention: indefinite (Ledger tier: run-record snapshots are kept forever)
-- engine: ReplacingMergeTree on event_id, where event_id hashes (runrecord,
-- source path, content_sha256, raw bytes); run_key is a function of the source
-- path, so a re-read of unchanged bytes collapses. No PARTITION BY, as above.
CREATE TABLE IF NOT EXISTS run_records
(
    event_id String,
    source LowCardinality(String) DEFAULT 'runrecord',
    project String,
    workflow String,
    run_id String,
    run_key String,
    source_path String,
    content_sha256 String,
    content_bytes UInt64,
    document String,
    schema_version String,
    run_status LowCardinality(String),
    run_number Nullable(UInt32),
    workflow_file String,
    workflow_title String,
    workflow_category String,
    steps_declared Nullable(UInt32),
    started String,
    started_parsed Nullable(DateTime64(3, 'UTC')),
    ended Nullable(String),
    ended_parsed Nullable(DateTime64(3, 'UTC')),
    created String,
    ts String,
    ts_parsed Nullable(DateTime64(3, 'UTC')),
    valid UInt8,
    invalid_reasons Array(String),
    after_run_end UInt8,
    ingested_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree
ORDER BY (run_key, event_id)
