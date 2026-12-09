"""Turn findings into ``detections`` rows (contracts/ddl/080_detections.sql).

Field names follow OCSF 1.9.0 Detection Finding flattened with underscores;
the numeric OCSF values (class 2004, category 2, severity and status ids) are
unverified against OCSF 1.9.0, as the contract says. A row carries evidence
pointers only: event ids, table names, and the rule's query parameters.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final

from crewdash.common import columns
from crewdash.detect.model import Finding, evidence_ids, iso

SEVERITY_IDS: Final[Mapping[str, int]] = {"info": 1, "low": 2, "medium": 3, "high": 4}
"""Detection severity to OCSF severity_id (contracts/interfaces.py SEVERITY_ID)."""

SEVERITY_NAMES: Final[Mapping[str, str]] = {
    "info": "Informational",
    "low": "Low",
    "medium": "Medium",
    "high": "High",
}
CLASS_UID: Final[int] = 2004
CATEGORY_UID: Final[int] = 2
STATUS_NEW: Final[tuple[int, str]] = (1, "New")
ACTIVITY_CREATE: Final[int] = 1
ACTIVITY_UPDATE: Final[int] = 2
MAX_PARAMS_CHARS: Final[int] = 4096
MAX_MESSAGE_CHARS: Final[int] = 500
MAX_TITLE_CHARS: Final[int] = 200

DETECTION_COLUMNS: Final[tuple[str, ...]] = columns.DETECTION_COLUMNS
"""The ``detections`` columns; a scope of SCOPE_FIELDS sits after ``count``."""


def severity_id(severity: str) -> int:
    """Return the OCSF severity_id of a detection severity."""
    return SEVERITY_IDS.get(severity, 0)


def evidence_params_json(params: Mapping[str, Any]) -> str:
    """Return compact JSON of the evidence params, trimmed to the column limit."""
    text = json.dumps(dict(params), sort_keys=True, separators=(",", ":"))
    if len(text) <= MAX_PARAMS_CHARS:
        return text
    trimmed: dict[str, Any] = {}
    for key in sorted(params):
        candidate = dict(trimmed, **{key: params[key]})
        if len(json.dumps(candidate, separators=(",", ":"))) > MAX_PARAMS_CHARS - 32:
            break
        trimmed = candidate
    trimmed["truncated"] = True
    return json.dumps(trimmed, sort_keys=True, separators=(",", ":"))


def detection_row(  # pylint: disable=too-many-arguments
    finding: Finding,
    *,
    title: str,
    tier: int,
    push_decision: str,
    now: datetime,
    activity_id: int = ACTIVITY_CREATE,
    acknowledged: int = 0,
    acknowledged_at: str | None = None,
    acknowledged_by: str = "",
    first_seen: datetime | None = None,
) -> dict[str, Any]:
    """Return one ``detections`` row (one key per column) for a finding."""
    status_id, status = STATUS_NEW
    first = first_seen if first_seen is not None else finding.first_seen
    return {
        "finding_uid": finding.finding_uid,
        "analytic_uid": finding.rule_id,
        "analytic_name": title[:120],
        "finding_title": f"{finding.rule_id} {title}"[:MAX_TITLE_CHARS],
        "message": finding.message[:MAX_MESSAGE_CHARS],
        "tier": tier,
        "severity_id": severity_id(finding.severity),
        "severity": SEVERITY_NAMES.get(finding.severity, "Unknown"),
        "status_id": status_id,
        "status": status,
        "activity_id": activity_id,
        "class_uid": CLASS_UID,
        "category_uid": CATEGORY_UID,
        "type_uid": CLASS_UID * 100 + activity_id,
        "time": iso(now),
        "first_seen_time": iso(min(first, finding.first_seen)),
        "last_seen_time": iso(finding.last_seen),
        "count": max(1, finding.count),
        "project": finding.project,
        "workflow": finding.workflow,
        "run_id": finding.run_id,
        "run_key": finding.run_key,
        "session_id": finding.session_id,
        "agent_id": finding.agent_id,
        "push_decision": push_decision,
        "evidence_event_ids": evidence_ids(finding.event_ids),
        "evidence_tables": sorted(set(finding.tables)),
        "evidence_params": evidence_params_json(finding.params),
        "acknowledged": acknowledged,
        "acknowledged_at": acknowledged_at,
        "acknowledged_by": acknowledged_by,
        "ingested_at": iso(now),
    }
