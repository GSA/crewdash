"""Column lists and vocabularies that several components share.

Each tuple follows the column order of its table in ``contracts/ddl`` (or the
enum of ``contracts/event.schema.json``). The ingest, queries, intake, detect,
audit, store, graphs, and ui modules keep their own public names and build them
from these tuples, so a list is spelled out in one place only.
"""

from __future__ import annotations

from typing import Final

TOKEN_COLUMNS: Final[tuple[str, ...]] = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
)
"""Token counters of ``sessions``, the ``agg_*`` rollups, and the API totals."""

TOOL_OUTCOME_COLUMNS: Final[tuple[str, ...]] = (
    "tool_calls",
    "tool_failures",
    "permission_denials",
)
"""Tool-call counters of ``sessions``, the ``agg_*`` rollups, and the API totals."""

SCOPE_COLUMNS: Final[tuple[str, ...]] = (
    "project",
    "workflow",
    "run_id",
    "run_key",
    "session_id",
    "agent_id",
)
"""The run and session scope of a ``detections`` row (and of a finding)."""

RUNS_INDEX_COLUMNS: Final[tuple[str, ...]] = (
    "project",
    "workflow",
    "run_id",
    "run_key",
    "workflow_key",
    "workflow_file",
    "workflow_title",
    "category",
    "run_number",
    "status",
    "started",
    "started_parsed",
    "ended",
    "ended_parsed",
    "steps_declared",
    "steps_done",
    "steps_total",
    "agents_launched",
    "agents_cap",
    "retries",
    "errors",
    "gates_requested",
    "gate_wait_seconds",
    "events_total",
    "events_invalid",
    "sessions_attributed",
    "input_tokens",
    "output_tokens",
    "cost_usd",
    "last_event_at",
    "has_run_record",
    "ingested_at",
)
"""Columns of ``runs_index`` (contracts/ddl), in order."""

SESSION_TEXT_COLUMNS: Final[tuple[str, ...]] = (
    "session_id",
    "project",
    "workflow",
    "run_id",
    "run_key",
    "attribution",
    "cwd",
    "git_branch",
    "claude_version",
    "main_model",
    "permission_mode",
)
"""The leading text columns of ``sessions``: identity, attribution, context."""

SESSION_COUNT_COLUMNS: Final[tuple[str, ...]] = (
    "agents_launched",
    "agents_open",
    *TOOL_OUTCOME_COLUMNS,
    "api_errors",
    *TOKEN_COLUMNS,
)
"""The integer counters of ``sessions``, in column order."""

SESSION_COLUMNS: Final[tuple[str, ...]] = (
    *SESSION_TEXT_COLUMNS,
    "started_at",
    "ended_at",
    "last_event_at",
    "state",
    "end_reason",
    *SESSION_COUNT_COLUMNS,
    "cost_usd",
    "sources",
    "ingested_at",
)
"""Columns of ``sessions`` (contracts/ddl), in order."""

DETECTION_COLUMNS: Final[tuple[str, ...]] = (
    "finding_uid",
    "analytic_uid",
    "analytic_name",
    "finding_title",
    "message",
    "tier",
    "severity_id",
    "severity",
    "status_id",
    "status",
    "activity_id",
    "class_uid",
    "category_uid",
    "type_uid",
    "time",
    "first_seen_time",
    "last_seen_time",
    "count",
    *SCOPE_COLUMNS,
    "push_decision",
    "evidence_event_ids",
    "evidence_tables",
    "evidence_params",
    "acknowledged",
    "acknowledged_at",
    "acknowledged_by",
    "ingested_at",
)
"""Columns of ``detections`` (contracts/ddl/080_detections.sql), in order."""

PIPELINE_HEALTH_COLUMNS: Final[tuple[str, ...]] = (
    "component",
    "check_name",
    "status",
    "value",
    "unit",
    "detail",
    "observed_at",
    "ingested_at",
)
"""Columns of ``pipeline_health`` (contracts/ddl), in order."""

HOOK_CONTENT_FIELDS: Final[tuple[str, ...]] = (
    "prompt",
    "tool_input",
    "tool_response",
    "last_assistant_message",
    "error",
    "error_details",
    "reason",
    "session_title",
    "background_tasks",
    "session_crons",
    "custom_instructions",
)
"""Content-class hook fields: hashed and sized, kept only when content is on."""

HOOK_META_FIELDS: Final[tuple[str, ...]] = (
    "prompt_id",
    "transcript_path",
    "cwd",
    "scratchpad_dir",
    "permission_mode",
    "effort",
    "agent_id",
    "agent_type",
    "tool_name",
    "tool_use_id",
    "mcp_server",
)
"""String meta fields of a hook post, its spool line, and ``hook_events``, in order."""

LEDGER_EVENT_NAMES: Final[tuple[str, ...]] = (
    "run_start",
    "run_end",
    "step_start",
    "step_end",
    "batch_start",
    "batch_complete",
    "gate_requested",
    "gate_resolved",
    "artifact_written",
    "item_complete",
    "check_result",
    "retry",
    "error",
    "budget",
    "handoff",
    "note",
)
"""The ledger ``event`` enum of contracts/event.schema.json, in schema order."""

STEP_TABLE_LABELS: Final[tuple[tuple[str, str], ...]] = (
    ("step", "Step"),
    ("name", "Name"),
    ("status", "Status"),
    ("declared", "Declared"),
)
"""The (key, label) columns every step table starts with (graph twin, run page)."""
