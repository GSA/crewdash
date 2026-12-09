"""Insert columns of the tables ingest writes, and the ledger-line validator.

The column tuples follow ``contracts/ddl/*.sql`` in order. ``validate_ledger_line`` applies
``contracts/event.schema.json`` by hand so that it can return the reason codes
listed under ``x-crewdash-invalid-reasons``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Final

from crewdash.common import columns

LEDGER_COLUMNS: Final[tuple[str, ...]] = (
    "event_id",
    "source",
    "project",
    "workflow",
    "run_id",
    "run_key",
    "source_path",
    "line_no",
    "byte_offset",
    "line_sha256",
    "line_bytes",
    "ts",
    "ts_parsed",
    "level",
    "step",
    "event",
    "message",
    "detail",
    "detail_present",
    "node",
    "valid",
    "invalid_reasons",
    "ts_out_of_order",
    "ingested_at",
)

RUN_RECORD_COLUMNS: Final[tuple[str, ...]] = (
    "event_id",
    "source",
    "project",
    "workflow",
    "run_id",
    "run_key",
    "source_path",
    "content_sha256",
    "content_bytes",
    "document",
    "schema_version",
    "run_status",
    "run_number",
    "workflow_file",
    "workflow_title",
    "workflow_category",
    "steps_declared",
    "started",
    "started_parsed",
    "ended",
    "ended_parsed",
    "created",
    "ts",
    "ts_parsed",
    "valid",
    "invalid_reasons",
    "after_run_end",
    "ingested_at",
)

HOOK_CONTENT_FIELDS: Final[tuple[str, ...]] = columns.HOOK_CONTENT_FIELDS
"""Content-class hook columns; NULL unless ``content.hooks`` is true."""

HOOK_STRING_FIELDS: Final[tuple[str, ...]] = (
    *columns.HOOK_META_FIELDS,
    "model",
    "session_source",
    "end_reason",
    "stop_error",
    "compact_trigger",
    "config_source",
    "config_file_path",
    "agent_transcript_path",
    "target_path_sha256",
)

HOOK_LIST_FIELDS: Final[tuple[str, ...]] = (
    "injection_pattern_ids",
    "sensitive_rule_ids",
    "secret_pattern_ids",
    "unknown_keys",
)

HOOK_FLAG_FIELDS: Final[tuple[str, ...]] = (
    "injection_flag",
    "sensitive_path_flag",
    "settings_path_flag",
    "truncated",
)


def _hook_columns() -> tuple[str, ...]:
    """Return the hook_events columns in DDL order."""
    head = (
        "event_id",
        "source",
        "spool_file",
        "line_no",
        "ts",
        "ts_parsed",
        "hook_event_name",
        "session_id",
        *columns.HOOK_META_FIELDS,
        "duration_ms",
        "is_interrupt",
        "model",
        "session_source",
        "end_reason",
        "stop_error",
        "compact_trigger",
        "config_source",
        "config_file_path",
        "stop_hook_active",
        "agent_transcript_path",
    )
    content: list[str] = []
    for name in HOOK_CONTENT_FIELDS:
        content.extend((name, f"{name}_sha256", f"{name}_bytes"))
    tail = (
        "target_path_sha256",
        "injection_flag",
        "injection_pattern_ids",
        "sensitive_path_flag",
        "sensitive_rule_ids",
        "settings_path_flag",
        "secret_pattern_ids",
        "body_bytes",
        "truncated",
        "unknown_keys",
        "ingested_at",
    )
    return head + tuple(content) + tail


HOOK_COLUMNS: Final[tuple[str, ...]] = _hook_columns()

TRANSCRIPT_COLUMNS: Final[tuple[str, ...]] = (
    "event_id",
    "source",
    "source_path",
    "line_no",
    "byte_offset",
    "ts",
    "ts_parsed",
    "line_type",
    "session_id",
    "agent_id",
    "parent_session_id",
    "parent_last_uuid",
    "is_sidechain",
    "entry_uuid",
    "parent_entry_uuid",
    "request_id",
    "claude_version",
    "cwd",
    "git_branch",
    "model",
    "stop_reason",
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "input_tokens_total",
    "tool_names",
    "tool_use_ids",
    "message_content",
    "message_content_sha256",
    "message_content_bytes",
    "is_subagent_file",
    "ingested_at",
)

AGENT_LINK_COLUMNS: Final[tuple[str, ...]] = (
    "session_id",
    "agent_id",
    "agent_type",
    "parent_agent_id",
    "spawn_tool_use_id",
    "candidate_tool_use_ids",
    "link_method",
    "link_rank",
    "spawned_at",
    "evidence_event_ids",
    "ingested_at",
)

PIPELINE_HEALTH_COLUMNS: Final[tuple[str, ...]] = columns.PIPELINE_HEALTH_COLUMNS

SESSION_COLUMNS: Final[tuple[str, ...]] = columns.SESSION_COLUMNS

RUNS_INDEX_COLUMNS: Final[tuple[str, ...]] = columns.RUNS_INDEX_COLUMNS

TABLE_COLUMNS: Final[dict[str, tuple[str, ...]]] = {
    "ledger_events": LEDGER_COLUMNS,
    "run_records": RUN_RECORD_COLUMNS,
    "hook_events": HOOK_COLUMNS,
    "transcript_meta": TRANSCRIPT_COLUMNS,
    "agent_links": AGENT_LINK_COLUMNS,
    "pipeline_health": PIPELINE_HEALTH_COLUMNS,
    "sessions": SESSION_COLUMNS,
    "runs_index": RUNS_INDEX_COLUMNS,
}

DEDUP_KEY_COLUMN: Final[dict[str, str]] = {
    "ledger_events": "run_key",
    "run_records": "run_key",
    "hook_events": "session_id",
    "transcript_meta": "session_id",
}
"""Tables keyed by ``event_id`` and the leading sorting-key column of each."""

# --------------------------------------------------------------------------
# Ledger-line validation (contracts/event.schema.json)
# --------------------------------------------------------------------------

LEDGER_REQUIRED: Final[tuple[str, ...]] = ("ts", "level", "step", "event", "message")
LEDGER_ALLOWED: Final[frozenset[str]] = frozenset(LEDGER_REQUIRED + ("detail",))
LEDGER_LEVELS: Final[frozenset[str]] = frozenset({"debug", "info", "warn", "error"})
LEDGER_EVENTS: Final[frozenset[str]] = frozenset(columns.LEDGER_EVENT_NAMES)
_STAMP_INSTANT: Final[re.Pattern[str]] = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?Z"
)
_STAMP_DATE: Final[re.Pattern[str]] = re.compile(r"[0-9]{4}(-[0-9]{2}(-[0-9]{2})?)?")
_STEP: Final[re.Pattern[str]] = re.compile(r"run|step-[0-9]{2,}")


def is_stamp(value: str) -> bool:
    """Return True for an instant, a date-only stamp, or ``'unknown'``."""
    return (
        value == "unknown"
        or _STAMP_INSTANT.fullmatch(value) is not None
        or _STAMP_DATE.fullmatch(value) is not None
    )


def _member(value: object, allowed: frozenset[str]) -> bool:
    """Return True when ``value`` is a string inside ``allowed``."""
    return isinstance(value, str) and value in allowed


def _string_reason(obj: Mapping[str, object], name: str) -> str | None:
    """Return ``type:<name>`` when a present field is not a string."""
    if name in obj and not isinstance(obj[name], str):
        return f"type:{name}"
    return None


def validate_ledger_line(obj: Mapping[str, object]) -> list[str]:
    """Return the invalid-reason codes of one parsed ledger object (empty = valid)."""
    reasons = [f"missing:{name}" for name in LEDGER_REQUIRED if name not in obj]
    reasons.extend(
        f"extra:{key}"
        for key in sorted(str(k) for k in obj)
        if key not in LEDGER_ALLOWED
    )
    ts_reason = _string_reason(obj, "ts")
    if ts_reason:
        reasons.append(ts_reason)
    elif "ts" in obj and not is_stamp(str(obj["ts"])):
        reasons.append("pattern:ts")
    if "level" in obj and not _member(obj["level"], LEDGER_LEVELS):
        reasons.append("enum:level")
    step_reason = _string_reason(obj, "step")
    if step_reason:
        reasons.append(step_reason)
    elif "step" in obj and _STEP.fullmatch(str(obj["step"])) is None:
        reasons.append("pattern:step")
    if "event" in obj and not _member(obj["event"], LEDGER_EVENTS):
        reasons.append("enum:event")
    message_reason = _string_reason(obj, "message")
    if message_reason:
        reasons.append(message_reason)
    detail = obj.get("detail")
    if "detail" in obj and detail is not None and not isinstance(detail, dict):
        reasons.append("type:detail")
    elif isinstance(detail, dict) and "node" in detail:
        if not isinstance(detail["node"], str):
            reasons.append("type:detail.node")
    return reasons
