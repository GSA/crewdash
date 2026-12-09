"""What a session's row needs from its transcript lines, reduced to a few facts.

A session's transcript holds tens of thousands of ``transcript_meta`` rows,
and the derivation used to read every one of them again whenever the session
got a new line (20 MB and half a second of Python per refresh on 2026-10-17).
The row needs only: the first and last line time, the folders seen and when
each was first seen, the newest git branch and Claude Code version, the
sub-agent files, the token usage summed once per response, and how often the
main agent used each model. ``facts_from_store`` asks the store for exactly
those with four small aggregating queries; ``facts_from_rows`` computes the
same from rows (the tests, and the two must agree: a store test compares
them).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from crewdash.ingest.derived_queries import (
    Q_TRANSCRIPT_CWDS,
    Q_TRANSCRIPT_FACTS,
    Q_TRANSCRIPT_MODELS,
    Q_TRANSCRIPT_USAGE,
    TRANSCRIPT_CWD_FIELDS,
    TRANSCRIPT_FACT_FIELDS,
    TRANSCRIPT_MODEL_FIELDS,
    TRANSCRIPT_USAGE_FIELDS,
)
from crewdash.ingest.derived_values import (
    EPOCH,
    _dedupe,
    _int,
    _latest,
    _text,
    _when,
    as_utc,
)

Select = Callable[[str, Sequence[str], Sequence[str]], list[dict[str, Any]]]
"""A keyed query: (sql, field names, keys) -> rows as dicts."""


@dataclass
class Usage:
    """Token usage summed over transcript responses."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_creation: int = 0
    seen: bool = False


@dataclass
class Newest:
    """The newest non-empty header values of a session's transcript lines."""

    claude_version: str = ""
    git_branch: str = ""


@dataclass
class TranscriptFacts:
    """The facts of one session's transcript lines that its row is made of."""

    rows: int = 0
    span: tuple[datetime | None, datetime | None] = (None, None)
    """First and last parsed line time."""
    newest: Newest = field(default_factory=Newest)
    file_agents: frozenset[str] = frozenset()
    cwds: tuple[tuple[datetime, str, str], ...] = ()
    """(first time seen, event id of that line, folder) per distinct folder."""
    usage: Usage = field(default_factory=Usage)
    model_counts: dict[str, int] = field(default_factory=dict)
    """Responses per model of the main agent (one per request id)."""


def usage_from_rows(lines: Iterable[Mapping[str, Any]]) -> Usage:
    """Sum usage once per response: lines sharing a requestId are one response."""
    groups: dict[tuple[str, str], list[int]] = {}
    for line in lines:
        if line.get("line_type") != "assistant":
            continue
        request = _text(line.get("request_id")) or f"line:{line['event_id']}"
        key = (_text(line.get("source_path")), request)
        values = [
            _int(line.get("input_tokens")),
            _int(line.get("output_tokens")),
            _int(line.get("cache_read_input_tokens")),
            _int(line.get("cache_creation_input_tokens")),
        ]
        current = groups.get(key)
        groups[key] = values if current is None else list(map(max, current, values))
    usage = Usage()
    for values in groups.values():
        usage.input_tokens += values[0]
        usage.output_tokens += values[1]
        usage.cache_read += values[2]
        usage.cache_creation += values[3]
    usage.seen = any(any(values) for values in groups.values())
    return usage


def facts_from_rows(rows_in: Iterable[Mapping[str, Any]]) -> TranscriptFacts:
    """Reduce stored transcript rows (any order, replays included) to facts."""
    rows = sorted(_dedupe(rows_in), key=lambda r: (_when(r), str(r["event_id"])))
    if not rows:
        return TranscriptFacts()
    times = [t for t in (as_utc(r.get("ts_parsed")) for r in rows) if t is not None]
    cwds: dict[str, tuple[datetime, str, str]] = {}
    for row in rows:
        cwd = _text(row.get("cwd"))
        if cwd and cwd not in cwds:
            cwds[cwd] = (_when(row), str(row["event_id"]), cwd)
    counts: Counter[str] = Counter()
    seen: set[tuple[str, str]] = set()
    for row in rows:
        if row.get("is_subagent_file") or row.get("line_type") != "assistant":
            continue
        model = _text(row.get("model"))
        request = _text(row.get("request_id")) or str(row["event_id"])
        if model and (model, request) not in seen:
            seen.add((model, request))
            counts[model] += 1
    return TranscriptFacts(
        rows=len(rows),
        span=(min(times), max(times)) if times else (None, None),
        newest=Newest(_latest(rows, "claude_version"), _latest(rows, "git_branch")),
        file_agents=frozenset(
            _text(r.get("agent_id")) for r in rows if r.get("is_subagent_file")
        )
        - {""},
        cwds=tuple(cwds.values()),
        usage=usage_from_rows(rows),
        model_counts=dict(counts),
    )


def facts_from_store(select: Select, keys: Sequence[str]) -> dict[str, TranscriptFacts]:
    """Return the facts of each session in ``keys`` that has transcript rows.

    Four aggregating queries, each a handful of rows per session, replace the
    read of every line.
    """
    facts: dict[str, TranscriptFacts] = {}
    for row in select(Q_TRANSCRIPT_FACTS, TRANSCRIPT_FACT_FIELDS, keys):
        facts[str(row["session_id"])] = TranscriptFacts(
            rows=_int(row.get("rows")),
            span=(as_utc(row.get("first_ts")), as_utc(row.get("last_ts"))),
            newest=Newest(
                _text(row.get("claude_version")), _text(row.get("git_branch"))
            ),
            file_agents=frozenset(
                str(a) for a in (row.get("file_agents") or ()) if str(a)
            ),
        )
    for row in select(Q_TRANSCRIPT_USAGE, TRANSCRIPT_USAGE_FIELDS, keys):
        found = facts.get(str(row["session_id"]))
        if found is not None:
            found.usage = Usage(
                _int(row.get("input_tokens")),
                _int(row.get("output_tokens")),
                _int(row.get("cache_read")),
                _int(row.get("cache_creation")),
                bool(_int(row.get("seen"))),
            )
    cwds: dict[str, list[tuple[datetime, str, str]]] = {}
    for row in select(Q_TRANSCRIPT_CWDS, TRANSCRIPT_CWD_FIELDS, keys):
        cwds.setdefault(str(row["session_id"]), []).append(
            (
                as_utc(row.get("first_ts")) or EPOCH,
                _text(row.get("event_id")),
                _text(row.get("cwd")),
            )
        )
    for session_id, seen in cwds.items():
        found = facts.get(session_id)
        if found is not None:
            found.cwds = tuple(sorted(seen))
    for row in select(Q_TRANSCRIPT_MODELS, TRANSCRIPT_MODEL_FIELDS, keys):
        found = facts.get(str(row["session_id"]))
        if found is not None:
            found.model_counts[_text(row.get("model"))] = _int(row.get("responses"))
    return facts


def main_model(facts: TranscriptFacts, hooks: Sequence[Mapping[str, Any]]) -> str:
    """Return the model most used by the main agent (SessionStart model else)."""
    if facts.model_counts:
        counts = facts.model_counts.items()
        return max(counts, key=lambda item: (item[1], item[0]))[0]
    models = [
        _text(h.get("model"))
        for h in hooks
        if h.get("hook_event_name") == "SessionStart"
    ]
    models = [m for m in models if m]
    return models[-1] if models else ""
