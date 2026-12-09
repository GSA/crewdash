"""Turn one hook post into one spool line (``contracts/hook_spool.schema.json``).

Everything here runs in memory. The content fields are screened (DET-10,
DET-20, DET-05, secret patterns) and then replaced by their SHA-256 and byte
length (``interfaces.content_twin``) before the caller writes anything; their
raw values reach the line only when ``crewdash.yaml`` sets ``content.hooks``.
Meta fields are kept from an allow-list; any other top-level key is recorded by
name in ``unknown_keys`` and its value dropped.

A body over ``ingest.max_record_bytes`` is not parsed: the caller keeps only its
head, from which :func:`build_truncated_line` recovers the plain string meta
fields, and the line carries ``truncated = 1`` with empty content twins.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final

from crewdash.common import columns
from crewdash.intake.screens import (
    WRITE_TOOLS,
    Screens,
    file_path_argument,
    path_arguments,
)
from crewdash.intake.seams import content_twin, normalize_for_hash

SPOOL_VERSION: Final[int] = 1

HOOK_EVENTS: Final[frozenset[str]] = frozenset(
    {
        "SessionStart",
        "UserPromptSubmit",
        "PreToolUse",
        "PostToolUse",
        "PostToolUseFailure",
        "PermissionDenied",
        "SubagentStart",
        "SubagentStop",
        "Stop",
        "StopFailure",
        "PreCompact",
        "ConfigChange",
        "SessionEnd",
    }
)
"""The 13 events the plugin sends (the spool schema's enum)."""

CONTENT_FIELDS: Final[tuple[str, ...]] = columns.HOOK_CONTENT_FIELDS
"""Content-class hook fields: hashed and sized, never stored by default."""

META_STRING_FIELDS: Final[tuple[str, ...]] = (
    *columns.HOOK_META_FIELDS,
    "model",
    "agent_transcript_path",
)
"""String meta fields kept under their own names."""

META_MAX_CHARS: Final[int] = 4096
"""Meta strings longer than this are cut (paths and ids are far shorter)."""

UNKNOWN_KEYS_MAX: Final[int] = 64
UNKNOWN_KEY_MAX_CHARS: Final[int] = 128

_COMMON_KEYS: Final[frozenset[str]] = frozenset(
    {"session_id", "hook_event_name", "duration_ms"}
    | {"is_interrupt", "stop_hook_active"}
    | set(META_STRING_FIELDS)
    | set(CONTENT_FIELDS)
)
_EVENT_KEYS: Final[Mapping[str, frozenset[str]]] = {
    "SessionStart": frozenset({"source"}),
    "ConfigChange": frozenset({"source", "file_path"}),
    "PreCompact": frozenset({"trigger"}),
}

SESSION_SOURCES: Final[frozenset[str]] = frozenset(
    {"startup", "resume", "clear", "compact", "fork"}
)
END_REASONS: Final[frozenset[str]] = frozenset(
    {"clear", "resume", "logout", "prompt_input_exit", "other"}
)
STOP_ERRORS: Final[frozenset[str]] = frozenset(
    {
        "rate_limit",
        "overloaded",
        "authentication_failed",
        "oauth_org_not_allowed",
        "account_on_hold",
        "billing_error",
        "invalid_request",
        "model_not_found",
        "server_error",
        "max_output_tokens",
        "cloud_credential_error",
        "unknown",
    }
)
COMPACT_TRIGGERS: Final[frozenset[str]] = frozenset({"manual", "auto"})

_SAFE_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,63}$")
_HEAD_FIELDS: Final[tuple[str, ...]] = ("session_id", "hook_event_name") + (
    META_STRING_FIELDS
)
_HEAD_STRING = re.compile(
    rb'"(' + b"|".join(name.encode() for name in _HEAD_FIELDS) + rb')"\s*:\s*'
    rb'"((?:[^"\\]|\\.){0,4096})"'
)


class IntakeReject(ValueError):
    """A post that cannot become a spool line; recorded in ``errors.jsonl``."""

    def __init__(self, kind: str, detail: str, hook_event_name: str = "") -> None:
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail
        self.hook_event_name = hook_event_name


def format_ts(moment: datetime) -> str:
    """Return ``moment`` as UTC ISO 8601 with milliseconds and a ``Z``."""
    utc = moment.astimezone(UTC)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def spool_file_name(moment: datetime) -> str:
    """Return the spool file name for a receive time: ``<UTC date>.jsonl``."""
    return moment.astimezone(UTC).strftime("%Y-%m-%d") + ".jsonl"


def safe_event_name(value: object) -> str:
    """Return a hook event name fit for an error line, or ''."""
    if isinstance(value, str) and _SAFE_NAME.match(value):
        return value
    return ""


def _content_text(value: object) -> str:
    """Return a content value as text: strings as given, JSON values compact.

    This is the text the screens read and, when ``content.hooks`` is on, the
    value stored; it equals the bytes ``content_twin`` hashes.
    """
    if isinstance(value, str):
        return value
    return normalize_for_hash(value).decode("utf-8", "replace")


def _flag(value: object) -> int | None:
    """Return a JSON boolean as 0 or 1, or None for anything else."""
    if isinstance(value, bool):
        return int(value)
    return None


def _meta_string(value: object) -> str | None:
    """Return a meta string, cut to ``META_MAX_CHARS``, or None if not a string."""
    if isinstance(value, str):
        return value[:META_MAX_CHARS]
    return None


def _empty_twins() -> dict[str, Any]:
    """Return every content twin as absent."""
    line: dict[str, Any] = {}
    for name in CONTENT_FIELDS:
        line[f"{name}_sha256"] = ""
        line[f"{name}_bytes"] = 0
    return line


def _unknown_keys(data: Mapping[str, Any], event: str) -> list[str]:
    """Return the names of top-level keys the intake does not recognize."""
    allowed = _COMMON_KEYS | _EVENT_KEYS.get(event, frozenset())
    names = sorted(
        str(key)[:UNKNOWN_KEY_MAX_CHARS] for key in data if key not in allowed
    )
    return names[:UNKNOWN_KEYS_MAX]


def _event_meta(data: Mapping[str, Any], event: str) -> dict[str, Any]:
    """Return the per-event fields mapped onto their spool columns."""
    meta: dict[str, Any] = {}
    source = _meta_string(data.get("source"))
    if event == "SessionStart" and source is not None:
        meta["session_source"] = source if source in SESSION_SOURCES else ""
    if event == "ConfigChange":
        if source is not None:
            meta["config_source"] = source
        file_path = _meta_string(data.get("file_path"))
        if file_path is not None:
            meta["config_file_path"] = file_path
    reason = data.get("reason")
    if event == "SessionEnd" and isinstance(reason, str):
        meta["end_reason"] = reason if reason in END_REASONS else ""
    error = data.get("error")
    if event == "StopFailure" and isinstance(error, str):
        meta["stop_error"] = error if error in STOP_ERRORS else ""
    trigger = data.get("trigger")
    if event == "PreCompact" and isinstance(trigger, str):
        meta["compact_trigger"] = trigger if trigger in COMPACT_TRIGGERS else ""
    return meta


def _numbers(data: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``duration_ms``, ``is_interrupt``, and ``stop_hook_active``."""
    out: dict[str, Any] = {}
    duration = data.get("duration_ms")
    if isinstance(duration, int) and not isinstance(duration, bool) and duration >= 0:
        out["duration_ms"] = duration
    for name in ("is_interrupt", "stop_hook_active"):
        if name in data:
            out[name] = _flag(data[name])
    return out


def _screens(data: Mapping[str, Any], event: str, screens: Screens) -> dict[str, Any]:
    """Run every screen on the raw values and return the derived columns."""
    tool_name = _meta_string(data.get("tool_name")) or ""
    tool_input = data.get("tool_input")
    target = file_path_argument(tool_input)
    injection: list[str] = []
    if data.get("tool_response") is not None:
        injection = screens.injection_ids(_content_text(data["tool_response"]))
    sensitive = screens.sensitive_ids(path_arguments(tool_name, tool_input))
    settings_flag = 0
    if target is not None and tool_name in WRITE_TOOLS:
        settings_flag = int(screens.is_settings_path(target))
    config_path = data.get("file_path")
    if event == "ConfigChange" and isinstance(config_path, str):
        settings_flag = max(settings_flag, int(screens.is_settings_path(config_path)))
    secrets = screens.secret_ids(
        _content_text(data[name])
        for name in CONTENT_FIELDS
        if data.get(name) is not None
    )
    return {
        "target_path_sha256": content_twin(target)[0] if target is not None else "",
        "injection_flag": int(bool(injection)),
        "injection_pattern_ids": injection,
        "sensitive_path_flag": int(bool(sensitive)),
        "sensitive_rule_ids": sensitive,
        "settings_path_flag": settings_flag,
        "secret_pattern_ids": secrets,
    }


def parse_body(body: bytes) -> dict[str, Any]:
    """Parse a hook body into its top-level mapping, or raise IntakeReject."""
    try:
        data = json.loads(body)
    except (UnicodeDecodeError, ValueError) as exc:
        raise IntakeReject("malformed_json", "the body is not JSON") from exc
    if not isinstance(data, dict):
        raise IntakeReject("not_object", "the body is not a JSON object")
    return data


def _check_identity(data: Mapping[str, Any]) -> tuple[str, str]:
    """Return the event name and session id, or raise IntakeReject."""
    event = data.get("hook_event_name")
    if not isinstance(event, str) or event not in HOOK_EVENTS:
        raise IntakeReject(
            "unknown_event",
            "hook_event_name is not a hooked event",
            safe_event_name(event),
        )
    session_id = data.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        raise IntakeReject("missing_session_id", "session_id is missing", event)
    return event, session_id[:META_MAX_CHARS]


def build_line(
    data: Mapping[str, Any],
    *,
    received: datetime,
    body_bytes: int,
    content_hooks: bool,
    screens: Screens,
) -> dict[str, Any]:
    """Return the spool line for one parsed hook body."""
    event, session_id = _check_identity(data)
    line: dict[str, Any] = {
        "spool_version": SPOOL_VERSION,
        "ts": format_ts(received),
        "hook_event_name": event,
        "session_id": session_id,
    }
    for name in META_STRING_FIELDS:
        value = _meta_string(data.get(name))
        if value is not None:
            line[name] = value
    line.update(_numbers(data))
    line.update(_event_meta(data, event))
    derived = _screens(data, event, screens)
    for name in CONTENT_FIELDS:
        value = data.get(name)
        if content_hooks and value is not None:
            line[name] = _content_text(value)
        digest, size = content_twin(value)
        line[f"{name}_sha256"] = digest
        line[f"{name}_bytes"] = size
    line.update(derived)
    line["body_bytes"] = body_bytes
    line["truncated"] = 0
    line["unknown_keys"] = _unknown_keys(data, event)
    return line


def build_truncated_line(
    head: bytes, *, received: datetime, body_bytes: int
) -> dict[str, Any]:
    """Return the spool line for an oversized body from the plain meta in its head.

    The first occurrence of each string meta field wins. The content twins stay
    empty and every screen reports nothing, because the body was not parsed.
    """
    found: dict[str, str] = {}
    for match in _HEAD_STRING.finditer(head):
        name = match.group(1).decode("ascii")
        if name in found:
            continue
        try:
            value = json.loads(b'"' + match.group(2) + b'"')
        except ValueError:
            continue
        if isinstance(value, str):
            found[name] = value[:META_MAX_CHARS]
    try:
        event, session_id = _check_identity(found)
    except IntakeReject as exc:
        raise IntakeReject(
            "oversized_unparsed",
            "an oversized body without a readable event name and session id",
            exc.hook_event_name,
        ) from exc
    line: dict[str, Any] = {
        "spool_version": SPOOL_VERSION,
        "ts": format_ts(received),
        "hook_event_name": event,
        "session_id": session_id,
    }
    for name in META_STRING_FIELDS:
        if name in found:
            line[name] = found[name]
    line.update(_empty_twins())
    line.update(
        {
            "target_path_sha256": "",
            "injection_flag": 0,
            "injection_pattern_ids": [],
            "sensitive_path_flag": 0,
            "sensitive_rule_ids": [],
            "settings_path_flag": 0,
            "secret_pattern_ids": [],
            "body_bytes": body_bytes,
            "truncated": 1,
            "unknown_keys": [],
        }
    )
    return line


def error_line(
    received: datetime, kind: str, detail: str, *, body_bytes: int, event: str = ""
) -> dict[str, Any]:
    """Return one ``errors.jsonl`` line; it never carries body content."""
    return {
        "ts": format_ts(received),
        "error": kind,
        "detail": detail,
        "body_bytes": body_bytes,
        "hook_event_name": event,
    }


def dumps(line: Mapping[str, Any]) -> str:
    """Serialize one line as compact JSON (UTF-8 text, keys in insertion order)."""
    return json.dumps(line, ensure_ascii=False, separators=(",", ":"))
