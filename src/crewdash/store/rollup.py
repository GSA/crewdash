"""Rollup materialized views for ``agg_hourly``, ``agg_daily``, ``agg_tool_daily``.

Each rollup is a refreshable materialized view in ``APPEND`` mode writing into
its ``ReplacingMergeTree(ingested_at)`` table. Every refresh:

1. finds the *touched* periods: hours (or days) holding a source row stored
   within the look-back window, or a row of a session whose attribution
   changed in it;
2. recomputes every group of those periods from deduplicated sources
   (``FINAL`` on the ReplacingMergeTree sources; OTel log records once per
   ``(session.id, event.sequence)``), so a recomputed group replaces its
   earlier version instead of adding to it;
3. writes a zero row (a tombstone) for every group of those periods that no
   longer exists, for example a session that moved from unattributed to a run,
   so sums over ``FINAL`` never count a group twice.

``agg_daily`` is recomputed from ``agg_hourly`` and ``agg_tool_daily`` from
``hook_events`` (DET-23 reads it). Source rows expiring by TTL touch nothing,
so a rollup outlives its hot sources.

Gate waits pair by the one rule of ``crewdash.common.gates`` (by ``detail.gate``
label, latest open first, in any step; unlabeled within the step), computed by
its SQL twin :func:`gate_waits_sql`, and count in the hour of the
``gate_resolved``.

The OTel exporter creates its tables only after the collector starts, which is
after ``migrate`` on a fresh install. :func:`ensure_views` therefore builds the
``agg_hourly`` view with the OTel parts only when ``otel_logs`` or
``otel_metrics_sum`` exists, and replaces the view once they appear; the
sealer service calls it periodically. ``migrate`` and the sealer go through
:func:`sync_rollups`, which recomputes every period once whenever a view's
definition changed, so no period keeps values from an older definition. The
OTel column names (``Timestamp``, ``LogAttributes``, ``TimeUnix``,
``MetricName``, ``Attributes``, ``Value``,
``AggregationTemporality``) and the Claude Code attribute names
(``event.name``, ``model``, ``query_source``, ``cost_usd``, ``*_tokens``,
``decision``) are unverified; a view that does not plan
(``EXPLAIN``) is not installed and the previous one stays.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from crewdash.common.columns import TOKEN_COLUMNS, TOOL_OUTCOME_COLUMNS
from crewdash.store.client import ChClient, StoreError, quote_ident, table_names
from crewdash.store.migrate import (
    KIND_VIEW,
    applied_migrations,
    ensure_migrations_table,
    record_migration,
)

LOG = logging.getLogger(__name__)

REFRESH_SECONDS: Final[int] = 30
ROLLUP_SETTINGS: Final[str] = "SETTINGS max_threads = 2"
"""Rollups are background work: two threads keep their memory small, so a
refresh never competes with the API and UI queries for the server's memory."""
LOOKBACK_SECONDS: Final[int] = 900
OTEL_LOOKBACK_SECONDS: Final[int] = 7200

HOURLY_KEYS: Final[tuple[str, ...]] = (
    "hour_start",
    "project",
    "workflow",
    "run_id",
    "session_id",
    "agent_id",
    "agent_kind",
    "model",
)
DAILY_KEYS: Final[tuple[str, ...]] = (
    "day_start",
    "project",
    "workflow",
    "agent_kind",
    "model",
)
TOOL_KEYS: Final[tuple[str, ...]] = ("day_start", "project", "workflow", "tool_name")
COUNTERS: Final[tuple[str, ...]] = (
    "ledger_events",
    "runs_started",
    "runs_ended",
    "steps_done",
    "gates_requested",
    "retries",
    "errors",
    "sessions_started",
    "agents_launched",
    "hook_events",
    *TOOL_OUTCOME_COLUMNS,
    "api_requests",
    "api_errors",
    *TOKEN_COLUMNS,
)
FLOATS: Final[tuple[str, ...]] = ("gate_wait_seconds", "cost_usd", "active_seconds")
TOOL_COUNTERS: Final[tuple[str, ...]] = ("tool_calls", "tool_failures")

SESSION_STARTS: Final[str] = "('startup', 'clear', 'fork', '')"
"""SessionStart sources that begin a session (resume and compact continue one)."""

SESSIONS_FINAL: Final[str] = (
    "(SELECT session_id, project, workflow, run_id FROM sessions FINAL)"
)


def _event_time(ts: str = "ts_parsed", fallback: str = "ingested_at") -> str:
    """Return a non-null UTC DateTime expression for a row's event time."""
    return f"toDateTime(coalesce({ts}, {fallback}), 'UTC')"


def _since(column: str, seconds: int | None) -> str:
    """Return a look-back condition on ``column``, or ``1`` for a full rebuild."""
    if seconds is None:
        return "1"
    return f"{column} >= now64(3) - INTERVAL {int(seconds)} SECOND"


def _metric_list(values: dict[str, str]) -> str:
    """Return the counter and float columns, defaulting each to zero."""
    parts = [f"toUInt64({values.get(name, '0')}) AS {name}" for name in COUNTERS]
    parts += [f"toFloat64({values.get(name, '0')}) AS {name}" for name in FLOATS]
    return ",\n    ".join(parts)


GATE_KEY_SQL: Final[str] = (
    "if(JSONHas(detail, 'gate') AND JSONType(detail, 'gate') != 'Null', "
    "concat('L', if(JSONType(detail, 'gate') = 'String', "
    "JSONExtractString(detail, 'gate'), JSONExtractRaw(detail, 'gate'))), "
    "concat('S', step))"
)
"""A gate line's pairing key: ``L`` + label (any step), else ``S`` + step."""

_GATE_ORDER: Final[str] = "PARTITION BY run_key, gkey ORDER BY line_no, event_id"


def gate_waits_sql() -> str:
    """Return the subquery that pairs gate lines as ``crewdash.common.gates`` does.

    One row per ``gate_resolved`` that closes a request: its ``event_id`` and
    ``wait_seconds`` (resolved minus requested, 0 when either stamp is unknown).
    Within a run and a pairing key, ``running`` is the sum of +1 per request and
    -1 per resolve in line order; the depth after a line is ``running`` minus
    ``least(0, earlier minimum)``, so a resolve with nothing open (depth 0) is
    ignored. A resolve at depth ``level`` closes the latest request that rose to
    that level before it (latest open first), which the ASOF join finds.
    """
    lines = (
        "SELECT event_id, run_key, event, ts_parsed, line_no, "  # nosec B608
        f"{GATE_KEY_SQL} AS gkey, if(event = 'gate_requested', 1, -1) AS delta "
        "FROM ledger_events FINAL "
        "WHERE event IN ('gate_requested', 'gate_resolved')"
    )
    walk = (
        "SELECT event_id, run_key, gkey, event, ts_parsed, "  # nosec B608
        f"sum(delta) OVER ({_GATE_ORDER} ROWS BETWEEN UNBOUNDED PRECEDING "
        "AND CURRENT ROW) AS running, "
        f"row_number() OVER ({_GATE_ORDER}) AS seq "
        f"FROM ({lines})"
    )
    levels = (
        "SELECT event_id, run_key, gkey, event, ts_parsed, seq, "  # nosec B608
        "running - least(toInt64(0), coalesce(prior_min, toInt64(0))) "
        "+ if(event = 'gate_resolved', 1, 0) AS level "
        "FROM (SELECT *, min(running) OVER (PARTITION BY run_key, gkey "
        "ORDER BY seq ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) "
        f"AS prior_min FROM ({walk}))"
    )
    return (
        f"(WITH gate_levels AS ({levels}) "  # nosec B608
        "SELECT r.event_id AS event_id, "
        "if(q.run_key = '' OR r.ts_parsed IS NULL OR q.ts_parsed IS NULL, 0, "
        "dateDiff('millisecond', assumeNotNull(q.ts_parsed), "
        "assumeNotNull(r.ts_parsed)) / 1000) AS wait_seconds "
        "FROM (SELECT * FROM gate_levels "
        "WHERE event = 'gate_resolved' AND level > 0) AS r "
        "ASOF LEFT JOIN (SELECT run_key, gkey, level, seq, ts_parsed "
        "FROM gate_levels WHERE event = 'gate_requested') AS q "
        "ON r.run_key = q.run_key AND r.gkey = q.gkey AND r.level = q.level "
        "AND r.seq > q.seq)"
    )


def _ledger_part(touched: str) -> str:
    """Return per-line hourly indicators from the run ledger."""
    metrics = {
        "ledger_events": "1",
        "runs_started": "l.event = 'run_start'",
        "runs_ended": "l.event = 'run_end'",
        "steps_done": "l.event = 'step_end'",
        "gates_requested": "l.event = 'gate_requested'",
        "retries": "l.event = 'retry'",
        "errors": "l.event = 'error' OR l.level = 'error'",
        "gate_wait_seconds": "g.wait_seconds",
    }
    hour = f"toStartOfHour({_event_time()})"
    gate_waits = gate_waits_sql()
    return f"""
SELECT
    l.hour_start AS hour_start, l.project AS project, l.workflow AS workflow,
    l.run_id AS run_id, '' AS session_id, '' AS agent_id, 'none' AS agent_kind,
    '' AS model,
    {_metric_list(metrics)}
FROM (SELECT event_id, project, workflow, run_id, event, level,
             {hour} AS hour_start FROM ledger_events FINAL
      WHERE {hour} IN (SELECT h FROM {touched})) AS l
LEFT JOIN {gate_waits} AS g ON g.event_id = l.event_id"""  # nosec B608


def _hook_part(touched: str) -> str:
    """Return per-event hourly indicators from hook events."""
    metrics = {
        "hook_events": "1",
        "sessions_started": (
            "e.hook_event_name = 'SessionStart' "
            f"AND e.session_source IN {SESSION_STARTS}"
        ),
        "agents_launched": "e.hook_event_name = 'SubagentStart'",
        "tool_calls": "e.hook_event_name = 'PreToolUse'",
        "tool_failures": "e.hook_event_name = 'PostToolUseFailure'",
        "permission_denials": "e.hook_event_name = 'PermissionDenied'",
    }
    hour = f"toStartOfHour({_event_time()})"
    return f"""
SELECT
    e.hour_start AS hour_start, s.project AS project, s.workflow AS workflow,
    s.run_id AS run_id, e.session_id AS session_id, e.agent_id AS agent_id,
    if(e.agent_id = '', 'main', 'subagent') AS agent_kind, '' AS model,
    {_metric_list(metrics)}
FROM (SELECT session_id, agent_id, hook_event_name, session_source,
             {hour} AS hour_start FROM hook_events FINAL
      WHERE {hour} IN (SELECT h FROM {touched})) AS e
LEFT JOIN {SESSIONS_FINAL} AS s ON s.session_id = e.session_id"""  # nosec B608


def _otel_logs_part(touched: str) -> str:
    """Return per-record hourly indicators from Claude Code OTel log events.

    unverified: exporter columns and Claude Code attribute names.
    """
    attr = "o.LogAttributes"
    name = f"{attr}['event.name']"
    tokens_in = (
        f"toUInt64OrZero({attr}['input_tokens']) "
        f"+ toUInt64OrZero({attr}['cache_read_tokens']) "
        f"+ toUInt64OrZero({attr}['cache_creation_tokens'])"
    )
    request = f"{name} = 'api_request'"
    metrics = {
        "api_requests": request,
        "api_errors": f"{name} = 'api_error'",
        "permission_denials": (
            f"{name} = 'tool_decision' AND {attr}['decision'] = 'reject'"
        ),
        "input_tokens": f"if({request}, {tokens_in}, 0)",
        "output_tokens": f"if({request}, toUInt64OrZero({attr}['output_tokens']), 0)",
        "cache_read_tokens": (
            f"if({request}, toUInt64OrZero({attr}['cache_read_tokens']), 0)"
        ),
        "cache_creation_tokens": (
            f"if({request}, toUInt64OrZero({attr}['cache_creation_tokens']), 0)"
        ),
        "cost_usd": f"if({request}, toFloat64OrZero({attr}['cost_usd']), 0)",
    }
    hour = "toStartOfHour(toDateTime(Timestamp, 'UTC'))"
    kind = f"{attr}['query_source']"
    return f"""
SELECT
    o.hour_start AS hour_start, s.project AS project, s.workflow AS workflow,
    s.run_id AS run_id, {attr}['session.id'] AS session_id,
    {attr}['agent_id'] AS agent_id,
    if({kind} IN ('main', 'subagent', 'auxiliary'), {kind}, 'none') AS agent_kind,
    {attr}['model'] AS model,
    {_metric_list(metrics)}
FROM (SELECT LogAttributes, {hour} AS hour_start FROM otel_logs
      WHERE {hour} IN (SELECT h FROM {touched})
      LIMIT 1 BY LogAttributes['session.id'], LogAttributes['event.sequence']) AS o
LEFT JOIN {SESSIONS_FINAL} AS s ON s.session_id = {attr}['session.id']
"""  # nosec B608


def _otel_metrics_part(touched: str) -> str:
    """Return hourly active time from delta ``active_time.total`` points.

    Cumulative points are left out rather than summed. unverified: metric
    name, columns, and temporality.
    """
    hour = "toStartOfHour(toDateTime(TimeUnix, 'UTC'))"
    metrics = {"active_seconds": "m.Value"}
    return f"""
SELECT
    m.hour_start AS hour_start, s.project AS project, s.workflow AS workflow,
    s.run_id AS run_id, m.Attributes['session.id'] AS session_id,
    '' AS agent_id, 'none' AS agent_kind, '' AS model,
    {_metric_list(metrics)}
FROM (SELECT ServiceName, MetricName, Attributes, TimeUnix, Value,
             {hour} AS hour_start FROM otel_metrics_sum
      WHERE MetricName = 'claude_code.active_time.total'
        AND AggregationTemporality = 1
        AND {hour} IN (SELECT h FROM {touched})
      LIMIT 1 BY ServiceName, MetricName, Attributes, TimeUnix) AS m
LEFT JOIN {SESSIONS_FINAL} AS s ON s.session_id = m.Attributes['session.id']
"""  # nosec B608


def _nonzero(alias: str, counters: Sequence[str], floats: Sequence[str]) -> str:
    """Return a condition that is true when any metric of a row is non-zero."""
    terms = [f"{alias}.{name} != 0" for name in (*counters, *floats)]
    return "(" + " OR ".join(terms) + ")"


def _tombstones(
    target: str, keys: Sequence[str], counters: Sequence[str], floats: Sequence[str]
) -> str:
    """Return zero rows for stored groups of touched periods missing from fresh."""
    period = keys[0]
    key_list = ", ".join(f"t.{key}" for key in keys)
    zeros = [f"toUInt64(0) AS {name}" for name in counters]
    zeros += [f"toFloat64(0) AS {name}" for name in floats]
    selected = ", ".join([f"t.{key} AS {key}" for key in keys] + zeros)
    fresh_keys = ", ".join(keys)
    return f"""
SELECT {selected}, now64(3) AS ingested_at
FROM (SELECT * FROM {target} FINAL
      WHERE {period} IN (SELECT h FROM touched)) AS t
WHERE ({key_list}) NOT IN (SELECT {fresh_keys} FROM fresh)
  AND {_nonzero('t', counters, floats)}"""  # nosec B608


def hourly_select(lookback: int | None = LOOKBACK_SECONDS, otel: bool = False) -> str:
    """Return the ``agg_hourly`` refresh query.

    ``lookback`` None recomputes every hour the sources hold (a rebuild).
    ``otel`` adds the OTel log and metric parts (the tables must exist).
    """
    hour_of = f"toStartOfHour({_event_time()})"
    recent = _since("ingested_at", lookback)
    # A session's hours are recomputed when its attribution changed: the
    # run_key of its newest version differs from the version before it (the
    # first version counts as a change when it is attributed). Every other
    # new version (last event, counts) leaves the hourly groups as they were,
    # and an active session gets one every few seconds.
    reattributed = (  # static text; `recent` interpolates an int only
        "SELECT session_id FROM (SELECT session_id, run_key, "  # nosec B608
        "ingested_at, lagInFrame(run_key, 1, '') OVER (PARTITION BY session_id "
        "ORDER BY ingested_at ROWS BETWEEN UNBOUNDED PRECEDING "
        "AND UNBOUNDED FOLLOWING) AS previous_run_key FROM sessions "
        f"WHERE session_id IN (SELECT session_id FROM sessions WHERE {recent})) "
        f"WHERE {recent} AND run_key != previous_run_key"
    )
    touched = [
        f"SELECT {hour_of} AS h FROM ledger_events WHERE {recent}",  # nosec B608
        f"SELECT {hour_of} AS h FROM hook_events WHERE {recent}",  # nosec B608
        f"SELECT {hour_of} AS h FROM hook_events WHERE session_id IN "  # nosec B608
        f"({reattributed})",
    ]
    parts = [_ledger_part("touched"), _hook_part("touched")]
    if otel:
        otel_window = None if lookback is None else OTEL_LOOKBACK_SECONDS
        touched.append(
            "SELECT toStartOfHour(toDateTime(Timestamp, 'UTC')) AS h "  # nosec B608
            f"FROM otel_logs WHERE {_since('Timestamp', otel_window)}"
        )
        touched.append(
            "SELECT toStartOfHour(toDateTime(TimeUnix, 'UTC')) AS h "  # nosec B608
            f"FROM otel_metrics_sum WHERE {_since('TimeUnix', otel_window)}"
        )
        parts += [_otel_logs_part("touched"), _otel_metrics_part("touched")]
    keys = ", ".join(HOURLY_KEYS)
    sums = ", ".join(f"sum({name}) AS {name}" for name in (*COUNTERS, *FLOATS))
    union = "\nUNION ALL\n".join(parts)
    touched_sql = "\nUNION DISTINCT\n".join(touched)
    return f"""
WITH
touched AS (
{touched_sql}
),
fresh AS (
SELECT {keys}, {sums}, now64(3) AS ingested_at
FROM (
{union}
)
GROUP BY {keys}
HAVING {_nonzero('fresh_row', COUNTERS, FLOATS).replace('fresh_row.', '')}
)
SELECT * FROM (
SELECT * FROM fresh
UNION ALL
{_tombstones('agg_hourly', HOURLY_KEYS, COUNTERS, FLOATS)}
)""".strip()  # nosec B608


def daily_select(lookback: int | None = LOOKBACK_SECONDS) -> str:
    """Return the ``agg_daily`` refresh query (recomputed from ``agg_hourly``)."""
    keys = ", ".join(DAILY_KEYS)
    group = ", ".join(DAILY_KEYS[1:])
    sums = ", ".join(f"sum({name}) AS {name}" for name in (*COUNTERS, *FLOATS))
    return f"""
WITH
touched AS (
SELECT DISTINCT toDate(hour_start) AS h FROM agg_hourly
WHERE {_since('ingested_at', lookback)}
),
fresh AS (
SELECT {keys}, {sums}, now64(3) AS ingested_at
FROM (SELECT *, toDate(hour_start) AS day_start FROM agg_hourly FINAL
      WHERE toDate(hour_start) IN (SELECT h FROM touched))
GROUP BY day_start, {group}
HAVING {_nonzero('x', COUNTERS, FLOATS).replace('x.', '')}
)
SELECT * FROM (
SELECT * FROM fresh
UNION ALL
{_tombstones('agg_daily', DAILY_KEYS, COUNTERS, FLOATS)}
)""".strip()  # nosec B608


def tool_daily_select(lookback: int | None = LOOKBACK_SECONDS) -> str:
    """Return the ``agg_tool_daily`` refresh query (from ``hook_events``)."""
    day_of = f"toDate({_event_time()})"
    keys = ", ".join(TOOL_KEYS)
    return f"""
WITH
touched AS (
SELECT {day_of} AS h FROM hook_events WHERE {_since('ingested_at', lookback)}
UNION DISTINCT
SELECT {day_of} AS h FROM hook_events WHERE session_id IN
  (SELECT session_id FROM sessions WHERE {_since('ingested_at', lookback)})
),
fresh AS (
SELECT e.day_start AS day_start, s.project AS project, s.workflow AS workflow,
    e.tool_name AS tool_name,
    toUInt64(countIf(e.hook_event_name = 'PreToolUse')) AS tool_calls,
    toUInt64(countIf(e.hook_event_name = 'PostToolUseFailure')) AS tool_failures,
    now64(3) AS ingested_at
FROM (SELECT session_id, tool_name, hook_event_name, {day_of} AS day_start
      FROM hook_events FINAL
      WHERE tool_name != '' AND {day_of} IN (SELECT h FROM touched)) AS e
LEFT JOIN {SESSIONS_FINAL} AS s ON s.session_id = e.session_id
GROUP BY day_start, project, workflow, tool_name
HAVING tool_calls != 0 OR tool_failures != 0
)
SELECT * FROM (
SELECT {keys}, tool_calls, tool_failures, ingested_at FROM fresh
UNION ALL
{_tombstones('agg_tool_daily', TOOL_KEYS, TOOL_COUNTERS, ())}
)""".strip()  # nosec B608


@dataclass(frozen=True)
class ViewSpec:
    """One rollup view: its name, target table, and refresh query."""

    name: str
    target: str
    select: str

    @property
    def definition(self) -> str:
        """The refresh query with its settings, as the view stores it."""
        return f"{self.select} {ROLLUP_SETTINGS}"

    def create_statement(self, database: str) -> str:
        """Return the ``CREATE MATERIALIZED VIEW`` statement in ``database``."""
        return (
            f"CREATE MATERIALIZED VIEW {quote_ident(database)}.{quote_ident(self.name)}"
            f" REFRESH EVERY {REFRESH_SECONDS} SECOND APPEND"
            f" TO {quote_ident(database)}.{quote_ident(self.target)}"
            f" AS {self.definition}"
        )

    @property
    def checksum(self) -> str:
        """SHA-256 of the view definition, recorded in ``schema_migrations``."""
        return hashlib.sha256(self.definition.encode("utf-8")).hexdigest()


def otel_tables_present(client: ChClient, database: str) -> bool:
    """Return whether the exporter tables the OTel parts read exist."""
    present = set(table_names(client, database))
    return {"otel_logs", "otel_metrics_sum"} <= present


def view_specs(otel: bool) -> list[ViewSpec]:
    """Return the rollup views in refresh-dependency order."""
    return [
        ViewSpec("agg_hourly_mv", "agg_hourly", hourly_select(otel=otel)),
        ViewSpec("agg_daily_mv", "agg_daily", daily_select()),
        ViewSpec("agg_tool_daily_mv", "agg_tool_daily", tool_daily_select()),
    ]


def _plans(client: ChClient, select: str) -> str:
    """Return '' when ClickHouse can plan ``select``, otherwise the error."""
    try:
        client.query(f"EXPLAIN PLAN {select}")
    except Exception as exc:  # pylint: disable=broad-exception-caught
        return str(exc)
    return ""


def ensure_views(client: ChClient, database: str, *, force: bool = False) -> list[str]:
    """Create or replace the rollup views whose query changed; return their names.

    ``client`` must be bound to ``database``. A view whose query does not plan
    is skipped and logged, and the view already installed keeps running.
    """
    ensure_migrations_table(client, database)
    recorded = applied_migrations(client, database, kind=KIND_VIEW)
    present = set(table_names(client, database))
    otel = otel_tables_present(client, database)
    changed: list[str] = []
    for spec in view_specs(otel):
        row = recorded.get(spec.name)
        if not force and spec.name in present and row and row.checksum == spec.checksum:
            continue
        problem = _plans(client, spec.definition)
        if problem:
            if spec.name in present:
                LOG.warning(
                    "kept view %s: new query does not plan: %s", spec.name, problem
                )
                continue
            raise StoreError(f"rollup view {spec.name} does not plan: {problem}")
        client.command(
            f"DROP VIEW IF EXISTS {quote_ident(database)}.{quote_ident(spec.name)}"
        )
        client.command(spec.create_statement(database))
        record_migration(
            client,
            database,
            version=spec.name,
            name=spec.name,
            kind=KIND_VIEW,
            checksum=spec.checksum,
            statements=1,
            duration_ms=0,
        )
        changed.append(spec.name)
        LOG.info("installed rollup view %s (otel=%s)", spec.name, otel)
    return changed


def _insert_columns(target: str) -> list[str]:
    """Return the column order of a rollup table."""
    if target == "agg_hourly":
        return [*HOURLY_KEYS, *COUNTERS, *FLOATS, "ingested_at"]
    if target == "agg_daily":
        return [*DAILY_KEYS, *COUNTERS, *FLOATS, "ingested_at"]
    return [*TOOL_KEYS, *TOOL_COUNTERS, "ingested_at"]


def refresh_now(client: ChClient, database: str, *, rebuild: bool = False) -> None:
    """Run the three rollups once, in order, without waiting for the views.

    ``rebuild`` recomputes every period the sources hold (after a restore or
    a long store outage). ``client`` must be bound to ``database``.
    """
    lookback = None if rebuild else LOOKBACK_SECONDS
    otel = otel_tables_present(client, database)
    steps = (
        ("agg_hourly", hourly_select(lookback, otel=otel)),
        ("agg_daily", daily_select(lookback)),
        ("agg_tool_daily", tool_daily_select(lookback)),
    )
    for target, select in steps:
        columns = ", ".join(_insert_columns(target))
        table = f"{quote_ident(database)}.{quote_ident(target)}"
        client.command(
            f"INSERT INTO {table} ({columns}) "  # nosec B608
            f"SELECT {columns} FROM ({select}) {ROLLUP_SETTINGS}"
        )


def sync_rollups(client: ChClient, database: str) -> tuple[list[str], bool]:
    """Install the rollup views whose definition changed; rebuild once if any did.

    A refreshable view recomputes only recently touched periods, so periods
    computed under an older definition would keep their old values. When any
    view is installed or replaced, every period the sources hold is
    recomputed once here (``refresh_now(rebuild=True)``). Returns the views
    installed and whether the rollups were rebuilt; with no change, nothing is
    rebuilt. ``client`` must be bound to ``database``.
    """
    changed = ensure_views(client, database)
    if not changed:
        return changed, False
    refresh_now(client, database, rebuild=True)
    LOG.info("rebuilt every rollup period after installing %s", ", ".join(changed))
    return changed, True
