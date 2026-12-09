"""Seed the lineage resolver from stored hook events when ingest starts.

The resolver keeps spawns and sub-agent starts in memory. Without seeding, a
parent's ``Agent``/``Task`` ``PreToolUse`` processed before a restart and the
``SubagentStart`` processed after it would give an ``ambiguous`` link instead
of ``inferred``. At start the service replays, through ``observe_hook``, the
stored rows inference needs: ``PreToolUse`` of the sub-agent tools,
``PostToolUse``/``PostToolUseFailure`` with a ``tool_use_id``, and
``SubagentStart``, ordered by ``ts_parsed`` and ``event_id``.

The rows are bounded to a window before the newest stored hook row (by
``ingested_at``), not before "now": after a long outage the lost state belongs
to the lines processed just before the stop. The links those calls return are
discarded: they were stored already, and ``agent_links`` keeps the highest rank.
"""

from __future__ import annotations

import math
from typing import Final

from crewdash.ingest.derived import QueryStore
from crewdash.ingest.derived_values import as_utc
from crewdash.ingest.ids import SUBAGENT_TOOLS
from crewdash.ingest.lineage import LineageResolver

__all__ = [
    "Q_SEED_HOOKS",
    "QueryStore",
    "SEED_FIELDS",
    "SEED_WINDOW_FACTOR",
    "seed_lineage",
    "seed_seconds",
]

SEED_WINDOW_FACTOR: Final[float] = 4.0
"""The seed window is this many lineage windows (design default)."""

SEED_FIELDS: Final[tuple[str, ...]] = (
    "event_id",
    "session_id",
    "hook_event_name",
    "ts_parsed",
    "tool_name",
    "tool_use_id",
    "agent_id",
    "agent_type",
)
Q_SEED_HOOKS: Final[str] = (
    "SELECT event_id, session_id, hook_event_name, ts_parsed, tool_name, "
    "tool_use_id, agent_id, agent_type FROM hook_events "
    "WHERE ingested_at >= (SELECT max(ingested_at) FROM hook_events) "
    "- toIntervalSecond({seconds:UInt32}) "
    "AND ((hook_event_name = 'PreToolUse' AND has({tools:Array(String)}, tool_name)) "
    "OR (hook_event_name IN ('PostToolUse', 'PostToolUseFailure') "
    "AND tool_use_id != '') "
    "OR hook_event_name = 'SubagentStart') "
    "ORDER BY ts_parsed, event_id"
)


def seed_seconds(window_seconds: float) -> int:
    """Return the seed window in whole seconds (at least 1)."""
    return max(int(math.ceil(window_seconds * SEED_WINDOW_FACTOR)), 1)


def seed_lineage(
    resolver: LineageResolver, store: QueryStore, window_seconds: float
) -> int:
    """Replay stored hook rows into ``resolver``; return how many were replayed.

    Raises ``StoreError`` when the store cannot answer; the caller decides.
    """
    parameters = {
        "seconds": seed_seconds(window_seconds),
        "tools": sorted(SUBAGENT_TOOLS),
    }
    rows = store.query(Q_SEED_HOOKS, parameters)
    for values in rows:
        row = dict(zip(SEED_FIELDS, values, strict=True))
        row["ts_parsed"] = as_utc(row["ts_parsed"])
        resolver.observe_hook(row)
    return len(rows)
