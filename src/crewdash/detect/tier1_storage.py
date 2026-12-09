"""Tier 1 detectors over what the store holds: DET-07 and DET-22.

DET-07 reports content-class values stored while their switch is off, and
secret patterns in stored values; DET-22 reports integrity breaks (run.json
changed after run_end, a failed audit seal, an indefinite table shrinking).
Both are deterministic like the rest of Tier 1, and
``crewdash.detect.tier1`` re-exports every public name here, so rule files
keep naming ``crewdash.detect.tier1:det07_content_in_storage`` and
``crewdash.detect.tier1:det22_integrity``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

import yaml

from crewdash.detect.model import (
    Dataset,
    Finding,
    HealthReading,
    LedgerLine,
    RunRecord,
    parse_ts,
    run_attribution,
)
from crewdash.detect.params import number

OTEL_CONTENT_KEYS: Final[tuple[str, ...]] = (
    "prompt",
    "prompt_text",
    "response",
    "tool_parameters",
    "tool_input",
    "body",
    "system_prompt",
)
"""otel_logs content-class attributes (contracts/fields.csv)."""

SPAN_CONTENT_KEYS: Final[tuple[str, ...]] = (
    "user_prompt",
    "tool_input",
    "file_path",
    "new_context",
    "response.model_output",
)
"""otel_traces content-class span attributes (contracts/fields.csv)."""

CONFIDENCE_RANK: Final[Mapping[str, int]] = {"low": 0, "medium": 1, "high": 2}
TERMINAL_STATUSES: Final[frozenset[str]] = frozenset(
    {"complete", "failed", "abandoned", "blocked"}
)
INDEFINITE_TABLES: Final[frozenset[str]] = frozenset(
    {
        "ledger_events",
        "run_records",
        "runs_index",
        "detections",
        "detections_catalog",
        "agg_daily",
        "agg_tool_daily",
    }
)
"""Tables with indefinite retention, whose row counts must never fall."""

Patterns = list[tuple[str, re.Pattern[str]]]
"""(pattern id, compiled regex) pairs at or above the configured confidence."""


# ---------------------------------------------------------------------------
# DET-07 Content or secret in storage
# ---------------------------------------------------------------------------


@lru_cache(maxsize=8)
def load_secret_patterns(path: str) -> tuple[tuple[str, str, re.Pattern[str]], ...]:
    """Return (id, confidence, compiled regex) for each secret pattern."""
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    out: list[tuple[str, str, re.Pattern[str]]] = []
    for item in data.get("patterns") or []:
        if isinstance(item, dict) and item.get("id") and item.get("regex"):
            out.append(
                (
                    str(item["id"]),
                    str(item.get("confidence", "low")),
                    re.compile(str(item["regex"])),
                )
            )
    return tuple(out)


def _patterns(params: Mapping[str, Any]) -> Patterns:
    """Return the secret patterns at or above the configured confidence."""
    from crewdash.detect.rules import (  # pylint: disable=import-outside-toplevel
        find_upward,
    )

    relative = str(params.get("secret_patterns") or "contracts/secret_patterns.yaml")
    candidate = Path(relative)
    path = candidate if candidate.is_absolute() else find_upward(relative)
    if path is None or not path.is_file():
        return []
    floor = CONFIDENCE_RANK.get(str(params.get("secret_min_confidence", "medium")), 1)
    return [
        (pid, regex)
        for pid, confidence, regex in load_secret_patterns(str(path))
        if CONFIDENCE_RANK.get(confidence, 0) >= floor
    ]


def _scan(text: str, patterns: Patterns) -> list[str]:
    """Return the ids of patterns that match ``text``; never the match."""
    if not text:
        return []
    return [pid for pid, regex in patterns if regex.search(text)]


@dataclass(frozen=True)
class Evidence:
    """Where one DET-07 hit was seen: the row's event id, time, and table."""

    event_id: str
    when: datetime
    table: str


@dataclass
class _HitGroup:
    """The DET-07 hits of one session, run, or the transcripts table."""

    scope: dict[str, str]
    kinds: set[str] = field(default_factory=set)
    ids: list[str] = field(default_factory=list)
    times: list[datetime] = field(default_factory=list)
    tables: set[str] = field(default_factory=set)


@dataclass
class StorageHits:
    """DET-07 hits grouped by ``s:<session>``, ``r:<run>``, or ``transcripts``.

    A group keeps the scope it was first seen with; each hit adds its kind,
    evidence id, time, and table.
    """

    patterns: Patterns
    groups: dict[str, _HitGroup] = field(default_factory=dict)

    def add(
        self, group: str, scope: Mapping[str, str], kind: str, evidence: Evidence
    ) -> None:
        """Record one hit of ``kind`` in ``group``."""
        entry = self.groups.setdefault(group, _HitGroup(scope=dict(scope)))
        entry.kinds.add(kind)
        entry.ids.append(evidence.event_id)
        entry.times.append(evidence.when)
        entry.tables.add(evidence.table)

    def add_secrets(
        self, group: str, scope: Mapping[str, str], text: str, evidence: Evidence
    ) -> None:
        """Record a ``secret:<id>`` hit for each pattern that matches ``text``."""
        for pid in _scan(text, self.patterns):
            self.add(group, scope, f"secret:{pid}", evidence)

    def findings(self) -> list[Finding]:
        """Return one finding per group, in group order.

        Stored content (a content column present while its switch is off) is
        the broken promise and is high. A secret-shaped value that the intake
        flagged on its way through (hashed, never stored) is worth knowing at
        medium: it says a secret passed through a tool, not that one is kept.
        """
        findings: list[Finding] = []
        for group in sorted(self.groups):
            entry = self.groups[group]
            kinds = sorted(entry.kinds)
            stored = [kind for kind in kinds if kind.startswith("content:")]
            if stored:
                message = f"content stored with its switch off: {', '.join(kinds)}"
            else:
                message = (
                    "secret-shaped text passed through a tool (hashed, not stored): "
                    + ", ".join(kinds)
                )
            findings.append(
                Finding(
                    rule_id="DET-07",
                    key=group,
                    message=message[:480],
                    severity="high" if stored else "medium",
                    first_seen=min(entry.times),
                    last_seen=max(entry.times),
                    count=len(entry.ids),
                    project=entry.scope.get("project", ""),
                    workflow=entry.scope.get("workflow", ""),
                    run_id=entry.scope.get("run_id", ""),
                    run_key=entry.scope.get("run_key", ""),
                    session_id=entry.scope.get("session_id", ""),
                    event_ids=list(entry.ids),
                    tables=sorted(entry.tables),
                    params={"kinds": kinds[:40]},
                )
            )
        return findings


def _session_scope(ds: Dataset, session_id: str) -> dict[str, str]:
    """Return a session's run attribution plus its session id."""
    return dict(run_attribution(ds, session_id), session_id=session_id)


def _run_row_scope(row: LedgerLine | RunRecord) -> dict[str, str]:
    """Return the run scope of a ledger line or run-record snapshot."""
    return {
        "project": row.project,
        "workflow": row.workflow,
        "run_id": row.run_id,
        "run_key": row.run_key,
    }


def _hook_hits(ds: Dataset, hits: StorageHits) -> None:
    """Hook content columns stored with hooks off; intake-flagged secrets."""
    for event in ds.hooks:
        scope = _session_scope(ds, event.session_id)
        group = f"s:{event.session_id}"
        evidence = Evidence(event.event_id, event.ts, "hook_events")
        if event.content_present and not ds.content.hooks:
            for column in event.content_present:
                hits.add(group, scope, f"content:hook_events.{column}", evidence)
        for pid in event.secret_pattern_ids:
            hits.add(group, scope, f"secret:{pid}", evidence)


def _otel_hits(
    ds: Dataset,
    items: Iterable[tuple[str, Mapping[str, str], Evidence]],
    content_keys: tuple[str, ...],
    hits: StorageHits,
) -> None:
    """OTel content attributes stored with otel off; secrets in any attribute.

    ``items`` are (session id, attributes, evidence) of log records or spans.
    """
    for session_id, attributes, evidence in items:
        scope = _session_scope(ds, session_id)
        group = f"s:{session_id}"
        if not ds.content.otel:
            for key in content_keys:
                if attributes.get(key):
                    hits.add(group, scope, f"content:{evidence.table}.{key}", evidence)
        for value in attributes.values():
            hits.add_secrets(group, scope, value, evidence)


def _transcript_hits(ds: Dataset, hits: StorageHits) -> None:
    """Transcript message content stored with transcripts off."""
    if ds.content.transcripts:
        return
    for event_id in ds.transcript_content_rows:
        hits.add(
            "transcripts",
            {},
            "content:transcript_meta.message_content",
            Evidence(event_id, ds.now, "transcript_meta"),
        )


def _run_file_hits(ds: Dataset, hits: StorageHits) -> None:
    """Secrets in ledger messages and details, then in run.json snapshots."""
    for line in ds.ledger:
        scope = _run_row_scope(line)
        evidence = Evidence(
            line.event_id, line.ts_parsed or line.ingested_at or ds.now, "ledger_events"
        )
        hits.add_secrets(f"r:{line.run_key}", scope, line.message, evidence)
        hits.add_secrets(f"r:{line.run_key}", scope, line.detail, evidence)
    for snapshot in ds.run_records:
        hits.add_secrets(
            f"r:{snapshot.run_key}",
            _run_row_scope(snapshot),
            snapshot.document,
            Evidence(snapshot.event_id, snapshot.ingested_at, "run_records"),
        )


def det07_content_in_storage(ds: Dataset, params: Mapping[str, Any]) -> list[Finding]:
    """Content-class values stored with their switch off; secrets in stored values."""
    hits = StorageHits(_patterns(params))
    _hook_hits(ds, hits)
    _otel_hits(
        ds,
        (
            (r.session_id, r.attributes, Evidence(r.event_id, r.ts, "otel_logs"))
            for r in ds.logs
        ),
        OTEL_CONTENT_KEYS,
        hits,
    )
    _otel_hits(
        ds,
        (
            (s.session_id, s.attributes, Evidence(s.event_id, s.start, "otel_traces"))
            for s in ds.spans
        ),
        SPAN_CONTENT_KEYS,
        hits,
    )
    _transcript_hits(ds, hits)
    _run_file_hits(ds, hits)
    return hits.findings()


# ---------------------------------------------------------------------------
# DET-22 Integrity break
# ---------------------------------------------------------------------------


def _run_end_time(ds: Dataset, run_key: str) -> datetime | None:
    """Return when a run ended: its run_end ledger line or a terminal run record."""
    ends = [
        line.ts_parsed
        for line in ds.ledger_by_run().get(run_key, [])
        if line.event == "run_end" and line.ts_parsed is not None
    ]
    for record in ds.records_by_run().get(run_key, []):
        run = record.parsed().get("run") or {}
        if isinstance(run, dict) and run.get("status") in TERMINAL_STATUSES:
            ended = parse_ts(run.get("ended"))
            if ended is not None:
                ends.append(ended)
    return min(ends) if ends else None


def _late_changes(ds: Dataset, grace: timedelta) -> list[Finding]:
    """Return a finding per run whose run.json changed after run_end plus grace."""
    findings: list[Finding] = []
    for run_key, records in sorted(ds.records_by_run().items()):
        end = _run_end_time(ds, run_key)
        seen: set[str] = set()
        late = []
        for index, record in enumerate(records):
            changed = index > 0 and record.content_sha256 not in seen
            seen.add(record.content_sha256)
            if changed and end is not None and record.ingested_at > end + grace:
                late.append(record)
        if late:
            rec = late[0]
            findings.append(
                Finding(
                    rule_id="DET-22",
                    key=f"{run_key}:after_run_end",
                    message=f"run.json changed {len(late)} time(s) after run_end",
                    severity="high",
                    first_seen=late[0].ingested_at,
                    last_seen=late[-1].ingested_at,
                    count=len(late),
                    project=rec.project,
                    workflow=rec.workflow,
                    run_id=rec.run_id,
                    run_key=run_key,
                    event_ids=[r.event_id for r in late],
                    tables=["run_records", "ledger_events"],
                    params={"content_sha256": [r.content_sha256 for r in late][:10]},
                )
            )
    return findings


def _rows_table(reading: HealthReading) -> str:
    """Return the table name a rows reading carries in detail.table, or ''."""
    try:
        return str((json.loads(reading.detail or "{}") or {}).get("table", ""))
    except (ValueError, AttributeError):
        return ""


def _health_breaks(ds: Dataset) -> list[Finding]:
    """Return failed seal checks and falls in an indefinite table's row count."""
    findings: list[Finding] = []
    previous: dict[tuple[str, str, str], float] = {}
    for reading in sorted(ds.health, key=lambda r: r.observed_at):
        # Producer semantics (store and sealer) are unverified here: a
        # seal check in status error is read as a chain mismatch, and a rows
        # reading carries its table name in detail.table.
        if reading.check_name == "seal" and reading.status == "error":
            findings.append(
                Finding(
                    rule_id="DET-22",
                    key=f"seal:{reading.component}:{reading.observed_at.isoformat()}",
                    message="audit seal check failed",
                    severity="high",
                    first_seen=reading.observed_at,
                    last_seen=reading.observed_at,
                    tables=["pipeline_health"],
                    params={"component": reading.component},
                )
            )
        if reading.unit != "rows" or reading.value is None:
            continue
        table = _rows_table(reading)
        if table not in INDEFINITE_TABLES:
            continue
        key = (reading.component, reading.check_name, table)
        before = previous.get(key)
        if before is not None and reading.value < before:
            findings.append(
                Finding(
                    rule_id="DET-22",
                    key=f"rows:{table}:{reading.observed_at.isoformat()}",
                    message=f"row count of {table} fell",
                    severity="high",
                    first_seen=reading.observed_at,
                    last_seen=reading.observed_at,
                    tables=["pipeline_health"],
                    params={"table": table, "before": before, "after": reading.value},
                )
            )
        previous[key] = reading.value
    return findings


def det22_integrity(ds: Dataset, params: Mapping[str, Any]) -> list[Finding]:
    """run.json changed after run_end; a failed seal; an indefinite row count fell."""
    grace = timedelta(seconds=number(params, "after_end_grace_seconds", 600.0))
    return _late_changes(ds, grace) + _health_breaks(ds)
