-- table: detections_catalog (source: derived), one row per loaded rule from
-- detections/DET-nn.yaml (contracts/detection.schema.json).
-- retention: indefinite (Detections tier: the catalog explains every detection)
-- engine: ReplacingMergeTree(ingested_at): the newest load of a rule wins.
CREATE TABLE IF NOT EXISTS detections_catalog
(
    analytic_uid LowCardinality(String),
    title String,
    tier UInt8,
    severity LowCardinality(String),
    severity_id UInt8,
    rule_status LowCardinality(String),
    schedule_kind LowCardinality(String),
    every_seconds Nullable(UInt32),
    inputs Array(String),
    params String,
    refs Array(String),
    budget_route LowCardinality(String),
    max_per_day Nullable(UInt32),
    rule_sha256 String,
    ingested_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(ingested_at)
ORDER BY analytic_uid
