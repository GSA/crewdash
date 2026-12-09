-- table: pipeline_health (source: derived), one reading per component check:
-- ingest lag per source, validation failures, collector queue, disk, last audit
-- seal, detector tier runs (DET-09), the hourly listener self-check (DET-06),
-- service health, and the end-to-end canary.
-- retention: 30 days (Hot tier; crewdash.yaml retention.hot_days; the store
-- applies a changed value with ALTER TABLE ... MODIFY TTL)
-- canary: ingest writes component 'canary', check_name 'e2e' every 60 s;
-- observed_at is when it was written and ingested_at when it was stored, so
-- value is the store lag in seconds; the API adds the screen lag at display.
-- engine: MergeTree (append only; readings are never replaced).
CREATE TABLE IF NOT EXISTS pipeline_health
(
    component LowCardinality(String),
    check_name LowCardinality(String),
    status LowCardinality(String),
    value Nullable(Float64),
    unit LowCardinality(String),
    detail String,
    observed_at DateTime64(3, 'UTC'),
    ingested_at DateTime64(3, 'UTC'),
    CONSTRAINT status_known CHECK status IN ('ok', 'warn', 'error', 'unknown')
)
ENGINE = MergeTree
PARTITION BY toYYYYMMDD(observed_at)
ORDER BY (component, check_name, observed_at)
TTL toDateTime(observed_at) + INTERVAL 30 DAY
