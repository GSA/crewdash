"""Retention: every table has a TTL or is listed as indefinite.

The tiers follow the Architecture's retention table and the ``retention:``
comment of each ``contracts/ddl`` file:

* hot (``retention.hot_days``, 30 by default): hook events, transcript
  metadata, pipeline health, and the OTel exporter tables (``otel_*``);
* rollup (``retention.rollup_hourly_days``, 400 by default): ``agg_hourly``,
  ``sessions``, and ``agent_links``;
* indefinite: the ledger tables, ``runs_index``, detections and their catalog,
  ``agg_daily``, ``agg_tool_daily``, and ``schema_migrations``.

The DDL writes the default TTLs. :func:`apply_retention` changes a table's TTL
with ``ALTER TABLE ... MODIFY TTL`` when ``crewdash.yaml`` asks for other days,
and :func:`check_retention` reports every table that breaks the policy.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal

from crewdash.config import Settings
from crewdash.store.client import ChClient, quote_ident

LOG = logging.getLogger(__name__)

Tier = Literal["hot", "rollup", "indefinite"]
VIEW_ENGINES: Final[frozenset[str]] = frozenset({"View", "MaterializedView"})
OTEL_PREFIX: Final[str] = "otel_"


@dataclass(frozen=True)
class TablePolicy:
    """The tier of one table and the expression its TTL is measured from."""

    tier: Tier
    ttl_base: str = ""


POLICY: Final[Mapping[str, TablePolicy]] = {
    "ledger_events": TablePolicy("indefinite"),
    "run_records": TablePolicy("indefinite"),
    "hook_events": TablePolicy("hot", "toDateTime(ingested_at)"),
    "transcript_meta": TablePolicy("hot", "toDateTime(ingested_at)"),
    "sessions": TablePolicy("rollup", "toDateTime(ingested_at)"),
    "agent_links": TablePolicy("rollup", "toDateTime(ingested_at)"),
    "runs_index": TablePolicy("indefinite"),
    "detections": TablePolicy("indefinite"),
    "detections_catalog": TablePolicy("indefinite"),
    "agg_hourly": TablePolicy("rollup", "hour_start"),
    "agg_daily": TablePolicy("indefinite"),
    "agg_tool_daily": TablePolicy("indefinite"),
    "pipeline_health": TablePolicy("hot", "toDateTime(observed_at)"),
    "schema_migrations": TablePolicy("indefinite"),
}
"""Every table the store creates, with its retention tier."""

_TTL: Final[re.Pattern[str]] = re.compile(
    r"\bTTL\s+(?P<base>.+?)\s*\+\s*(?:"
    r"toInterval(?P<fn_unit>Second|Minute|Hour|Day|Week)\((?P<fn_n>\d+)\)"
    r"|INTERVAL\s+(?P<kw_n>\d+)\s+(?P<kw_unit>SECOND|MINUTE|HOUR|DAY|WEEK)"
    r")",
    re.IGNORECASE,
)
_SECONDS: Final[Mapping[str, int]] = {
    "second": 1,
    "minute": 60,
    "hour": 3600,
    "day": 86400,
    "week": 604800,
}


@dataclass(frozen=True)
class TableTtl:
    """A table's TTL as found in its ``CREATE`` statement."""

    base: str
    days: float


def parse_ttl(create_query: str) -> TableTtl | None:
    """Return the table-level TTL of a ``CREATE TABLE`` statement, or None.

    Accepts the forms ClickHouse prints (``+ toIntervalDay(30)``) and the forms
    the DDL is written in (``+ INTERVAL 30 DAY``).
    """
    match = _TTL.search(create_query)
    if match is None:
        return None
    unit = (match.group("fn_unit") or match.group("kw_unit")).lower()
    count = int(match.group("fn_n") or match.group("kw_n"))
    days = count * _SECONDS[unit] / 86400
    return TableTtl(base=match.group("base").strip(), days=days)


def policy_for(table: str) -> TablePolicy | None:
    """Return the policy of ``table``; ``otel_*`` tables are hot."""
    if table in POLICY:
        return POLICY[table]
    if table.startswith(OTEL_PREFIX):
        return TablePolicy("hot")
    return None


def tier_days(settings: Settings, tier: Tier) -> int | None:
    """Return the configured days of a tier; None for indefinite."""
    if tier == "hot":
        return settings.retention.hot_days
    if tier == "rollup":
        return settings.retention.rollup_hourly_days
    return None


@dataclass(frozen=True)
class TableInfo:
    """A stored table's engine and ``CREATE`` statement."""

    name: str
    engine: str
    create_query: str


def stored_tables(client: ChClient, database: str) -> list[TableInfo]:
    """Return every table of ``database`` that holds rows (views excluded)."""
    rows = client.query(
        "SELECT name, engine, create_table_query FROM system.tables "
        "WHERE database = {db:String} ORDER BY name",
        parameters={"db": database},
    ).result_rows
    return [
        TableInfo(name=str(row[0]), engine=str(row[1]), create_query=str(row[2]))
        for row in rows
        if str(row[1]) not in VIEW_ENGINES
    ]


@dataclass(frozen=True)
class RetentionFinding:
    """One table that breaks the retention policy."""

    table: str
    problem: str


def check_retention(
    client: ChClient, database: str, settings: Settings
) -> list[RetentionFinding]:
    """Return every table without its policy TTL or an indefinite listing."""
    findings: list[RetentionFinding] = []
    for table in stored_tables(client, database):
        policy = policy_for(table.name)
        ttl = parse_ttl(table.create_query)
        if policy is None:
            findings.append(RetentionFinding(table.name, "no retention policy"))
            continue
        days = tier_days(settings, policy.tier)
        if days is None:
            if ttl is not None:
                findings.append(
                    RetentionFinding(table.name, "indefinite table has a TTL")
                )
            continue
        if ttl is None:
            findings.append(
                RetentionFinding(table.name, f"no TTL ({days} days expected)")
            )
        elif abs(ttl.days - days) > 1e-9:
            findings.append(
                RetentionFinding(
                    table.name, f"TTL is {ttl.days:g} days, {days} days expected"
                )
            )
    return findings


def apply_retention(client: ChClient, database: str, settings: Settings) -> list[str]:
    """Bring every TTL in line with ``crewdash.yaml``; return the tables changed.

    A table whose TTL base cannot be read (an exporter table in a shape this
    module does not know) is left as it is and logged.
    """
    changed: list[str] = []
    for table in stored_tables(client, database):
        policy = policy_for(table.name)
        if policy is None:
            continue
        days = tier_days(settings, policy.tier)
        if days is None:
            continue
        ttl = parse_ttl(table.create_query)
        base = policy.ttl_base or (ttl.base if ttl else "")
        if not base:
            LOG.warning("cannot read the TTL of %s; left unchanged", table.name)
            continue
        if ttl is not None and abs(ttl.days - days) <= 1e-9:
            continue
        statement = (
            f"ALTER TABLE {quote_ident(database)}.{quote_ident(table.name)} "
            f"MODIFY TTL {base} + INTERVAL {int(days)} DAY"
        )
        client.command(statement)
        changed.append(table.name)
        LOG.info("set the TTL of %s to %d days", table.name, days)
    return changed
