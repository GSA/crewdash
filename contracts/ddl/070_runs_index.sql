-- table: runs_index (source: derived), one row per run keyed by (project,
-- workflow, run_id), rebuilt from ledger_events and run_records.
-- retention: indefinite (Ledger tier: it summarizes ledger data kept forever)
-- engine: ReplacingMergeTree(ingested_at): the newest version of a run wins.
-- status comes from run.json run.status, or from the ledger (running until a
-- run_end line) when the run has no run record.
CREATE TABLE IF NOT EXISTS runs_index
(
    project String,
    workflow String,
    run_id String,
    run_key String,
    workflow_key String,
    workflow_file String,
    workflow_title String,
    category String,
    run_number Nullable(UInt32),
    status LowCardinality(String),
    started String,
    started_parsed Nullable(DateTime64(3, 'UTC')),
    ended Nullable(String),
    ended_parsed Nullable(DateTime64(3, 'UTC')),
    steps_declared Nullable(UInt32),
    steps_done UInt32,
    steps_total UInt32,
    agents_launched UInt32,
    agents_cap Nullable(UInt32),
    retries UInt32,
    errors UInt32,
    gates_requested UInt32,
    gate_wait_seconds Float64,
    events_total UInt64,
    events_invalid UInt64,
    sessions_attributed UInt32,
    input_tokens UInt64,
    output_tokens UInt64,
    cost_usd Float64,
    last_event_at Nullable(DateTime64(3, 'UTC')),
    has_run_record UInt8,
    ingested_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(ingested_at)
ORDER BY (project, workflow, run_id)
