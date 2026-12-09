-- table: ledger_events (source: ledger), one row per events.jsonl line, valid
-- or not; DET-03 reads valid and invalid_reasons.
-- retention: indefinite (Ledger tier: run-ledger events are kept forever)
-- engine: ReplacingMergeTree on event_id. The sorting key ends in event_id, and
-- run_key is a function of the source path that event_id hashes, so a replayed
-- line collapses onto its first copy. There is no PARTITION BY because
-- ReplacingMergeTree collapses rows only within one partition. Merges are
-- eventual: counts use uniqExact(event_id) or FINAL.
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
CREATE TABLE IF NOT EXISTS ledger_events
(
    event_id String,
    source LowCardinality(String) DEFAULT 'ledger',
    project String,
    workflow String,
    run_id String,
    run_key String,
    source_path String,
    line_no UInt64,
    byte_offset UInt64,
    line_sha256 String,
    line_bytes UInt32,
    ts String,
    ts_parsed Nullable(DateTime64(3, 'UTC')),
    level LowCardinality(String),
    step String,
    event LowCardinality(String),
    message String,
    detail String,
    detail_present UInt8,
    node String,
    valid UInt8,
    invalid_reasons Array(String),
    ts_out_of_order UInt8,
    ingested_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree
ORDER BY (run_key, event_id)
SETTINGS non_replicated_deduplication_window = 1000
