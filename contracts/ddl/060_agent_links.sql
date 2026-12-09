-- table: agent_links (source: derived), one lineage link per sub-agent, keyed by
-- (session_id, agent_id), so nested sub-agents form a tree.
-- retention: 400 days (Rollups tier, as sessions: crewdash.yaml
-- retention.rollup_hourly_days). Not in the Architecture's retention table;
-- it follows sessions.
-- lineage order: trace > hook > transcript > inferred > ambiguous. link_rank is
-- the Enum8 value of link_method and is the ReplacingMergeTree version, so a
-- merge always keeps the strongest link: a later, stronger source upgrades a
-- link and a weaker one can never downgrade it. On equal rank the newest insert
-- wins. Ingest writes the current strongest link with every update; queries use
-- FINAL or argMax(..., link_rank).
-- parent_agent_id is '' for the session's main agent. spawn_tool_use_id is ''
-- when unknown; an ambiguous link lists every candidate spawn in
-- candidate_tool_use_ids and is never guessed.
CREATE TABLE IF NOT EXISTS agent_links
(
    session_id String,
    agent_id String,
    agent_type String,
    parent_agent_id String,
    spawn_tool_use_id String,
    candidate_tool_use_ids Array(String),
    link_method Enum8('ambiguous' = 1, 'inferred' = 2, 'transcript' = 3, 'hook' = 4, 'trace' = 5),
    link_rank UInt8 DEFAULT toUInt8(CAST(link_method, 'Int8')),
    spawned_at Nullable(DateTime64(3, 'UTC')),
    evidence_event_ids Array(String),
    ingested_at DateTime64(3, 'UTC'),
    CONSTRAINT link_rank_matches_method CHECK link_rank = toUInt8(CAST(link_method, 'Int8'))
)
ENGINE = ReplacingMergeTree(link_rank)
ORDER BY (session_id, agent_id)
TTL toDateTime(ingested_at) + INTERVAL 400 DAY
