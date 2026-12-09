-- table: detections (source: derived), one row per finding, written by the
-- detect service. Column names borrow OCSF 1.9.0 Detection Finding fields
-- (finding_info.uid -> finding_uid, finding_info.title -> finding_title,
-- finding_info.analytic.uid -> analytic_uid, finding_info.analytic.name ->
-- analytic_name, finding_info.first_seen_time / last_seen_time, severity_id,
-- severity, status_id, status, activity_id, class_uid, category_uid, type_uid,
-- time, count, message). The OCSF numeric defaults below (class 2004, category 2,
-- type 200401) are unverified against OCSF 1.9.0 until checked.
-- retention: indefinite (Detections tier: detections with evidence pointers)
-- evidence: event ids, table names, and the rule's query parameters only, never
-- content.
-- engine: ReplacingMergeTree(ingested_at): the newest version of a finding wins.
-- The API's acknowledge call (database user crewdash_ack: SELECT and INSERT on
-- this table only) inserts a new version with acknowledged = 1; the detect
-- engine carries acknowledged, acknowledged_at, and acknowledged_by forward
-- whenever it writes a new version of a finding.
CREATE TABLE IF NOT EXISTS detections
(
    finding_uid String,
    analytic_uid LowCardinality(String),
    analytic_name String,
    finding_title String,
    message String,
    tier UInt8,
    severity_id UInt8,
    severity LowCardinality(String),
    status_id UInt8,
    status LowCardinality(String),
    activity_id UInt8,
    class_uid UInt16 DEFAULT 2004,
    category_uid UInt8 DEFAULT 2,
    type_uid UInt32 DEFAULT 200401,
    time DateTime64(3, 'UTC'),
    first_seen_time DateTime64(3, 'UTC'),
    last_seen_time DateTime64(3, 'UTC'),
    count UInt32,
    project String,
    workflow String,
    run_id String,
    run_key String,
    session_id String,
    agent_id String,
    push_decision LowCardinality(String),
    evidence_event_ids Array(String),
    evidence_tables Array(String),
    evidence_params String,
    acknowledged UInt8,
    acknowledged_at Nullable(DateTime64(3, 'UTC')),
    acknowledged_by String,
    ingested_at DateTime64(3, 'UTC'),
    CONSTRAINT severity_id_ocsf CHECK severity_id IN (0, 1, 2, 3, 4, 5, 6, 99),
    CONSTRAINT push_decision_known CHECK push_decision IN ('push', 'digest', 'dashboard')
)
ENGINE = ReplacingMergeTree(ingested_at)
ORDER BY finding_uid
