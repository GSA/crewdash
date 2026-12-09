"""Tier 1 detectors: deterministic rules run on every ingest batch.

A Tier 1 alert on clean history is a bug, so every rule here
fires only on a condition that clean history cannot produce: a flag set by the
intake, a contract violation, or an explicit threshold breach. Each detector
takes the windowed ``Dataset`` and the rule's ``params`` and returns findings
whose keys are stable, so re-running on the same evidence never duplicates an
alert.

DET-07 and DET-22, which read what the store holds, live in
``crewdash.detect.tier1_storage`` and are re-exported here.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from crewdash.detect.model import (
    Dataset,
    Finding,
    GateKey,
    HookEvent,
    LedgerLine,
    RunInfo,
    RunRecord,
    canonical_tool,
    gate_events,
    parse_ts,
    run_attribution,
    run_scope,
    sessions_by_scope,
    sha256_hex,
)
from crewdash.detect.params import number, strings
from crewdash.detect.tier1_gaps import det09_telemetry_gap
from crewdash.detect.tier1_storage import (
    CONFIDENCE_RANK,
    INDEFINITE_TABLES,
    OTEL_CONTENT_KEYS,
    SPAN_CONTENT_KEYS,
    TERMINAL_STATUSES,
    det07_content_in_storage,
    det22_integrity,
    load_secret_patterns,
)

__all__ = [
    # Re-exported from crewdash.detect.tier1_gaps and tier1_storage (rule
    # files name them here).
    "det09_telemetry_gap",
    "CONFIDENCE_RANK",
    "INDEFINITE_TABLES",
    "OTEL_CONTENT_KEYS",
    "SPAN_CONTENT_KEYS",
    "TERMINAL_STATUSES",
    "det07_content_in_storage",
    "det22_integrity",
    "load_secret_patterns",
    # Defined here.
    "DEFAULT_VOLATILE_KEYS",
    "EXTENSION_EVENTS",
    "det01_parallel_network",
    "det02_agent_cap",
    "det03_ledger_contract",
    "det04_temporal",
    "det05_settings_tampering",
    "det08_first_seen_extension",
    "det10_instruction_text",
    "det20_sensitive_egress",
    "det21_hard_ceiling",
]

Interval = tuple[datetime, datetime, str, str]
"""A finished network call: (start, end, event id, tool_use_id)."""


# ---------------------------------------------------------------------------
# DET-01 Parallel network requests in a policy-bound run
# ---------------------------------------------------------------------------


CONFIG_CHANGE: Final[str] = "ConfigChange"
"""The hook Claude Code sends when a settings file changed (DET-05)."""
ECHO_TOOLS: Final[tuple[str, ...]] = ("Write", "Edit", "MultiEdit", "NotebookEdit")
"""Tools whose result echoes the agent's own input; not screened by DET-10."""


def _network_intervals(ds: Dataset, session_id: str, tools: set[str]) -> list[Interval]:
    """Return (start, end, event id, tool_use_id) of finished network tool calls.

    Hook PreToolUse/PostToolUse pairs come first; ``claude_code.tool`` spans
    add calls whose hooks are missing. Sub-agent calls (spawned through
    ``Agent`` or its alias ``Task``) carry the parent session id, so calls made
    by concurrent sub-agents of one run are compared too.
    """
    out: list[Interval] = []
    starts: dict[str, HookEvent] = {}
    for event in ds.hooks_by_session().get(session_id, []):
        if event.tool_name not in tools or not event.tool_use_id:
            continue
        if event.hook_event_name == "PreToolUse":
            starts[event.tool_use_id] = event
        elif event.hook_event_name in ("PostToolUse", "PostToolUseFailure"):
            pre = starts.pop(event.tool_use_id, None)
            if pre is not None:
                begin = pre.ts
            elif event.duration_ms is not None:
                begin = event.ts - timedelta(milliseconds=event.duration_ms)
            else:
                continue
            out.append((begin, event.ts, event.event_id, event.tool_use_id))
    seen = {item[3] for item in out}
    for span in ds.spans:
        if span.session_id != session_id or span.name != "claude_code.tool":
            continue
        if span.attributes.get("tool_name", "") not in tools:
            continue
        use_id = span.attributes.get("tool_use_id") or span.attributes.get(
            "gen_ai.tool.call.id", ""
        )
        if use_id and use_id in seen:
            continue
        out.append((span.start, span.end, span.event_id, use_id))
    return out


def _overlapping(intervals: Sequence[Interval], min_overlap: float) -> list[Interval]:
    """Return both members of each pair that overlaps by ``min_overlap`` seconds.

    ``intervals`` must be sorted; a pair appears as two consecutive items.
    """
    pairs: list[Interval] = []
    for i, first in enumerate(intervals):
        for second in intervals[i + 1 :]:
            if second[0] >= first[1]:
                break
            overlap = (min(first[1], second[1]) - second[0]).total_seconds()
            if overlap >= min_overlap:
                pairs.extend((first, second))
    return pairs


def det01_parallel_network(ds: Dataset, params: Mapping[str, Any]) -> list[Finding]:
    """Interval overlap of two network operations in one attributed run."""
    tools = strings(params, "network_tools", ("WebSearch", "WebFetch"))
    min_overlap = number(params, "min_overlap_seconds", 1.0)
    require_run = bool(params.get("require_attributed_run", True))
    by_run: dict[str, list[Interval]] = defaultdict(list)
    scopes: dict[str, dict[str, str]] = {}
    for session_id in ds.session_ids():
        scope = run_attribution(ds, session_id)
        group = scope["run_key"] or (f"session:{session_id}" if not require_run else "")
        if not group:
            continue
        scopes[group] = dict(scope, session_id=session_id)
        by_run[group].extend(_network_intervals(ds, session_id, tools))
    findings: list[Finding] = []
    for group, intervals in sorted(by_run.items()):
        intervals.sort()
        pairs = _overlapping(intervals, min_overlap)
        if not pairs:
            continue
        scope = scopes[group]
        findings.append(
            Finding(
                rule_id="DET-01",
                key=group,
                message=(
                    f"{len(pairs) // 2} overlapping network tool call pair(s) in one "
                    "policy-bound run"
                ),
                severity="low",
                first_seen=min(p[0] for p in pairs),
                last_seen=max(p[1] for p in pairs),
                count=len(pairs) // 2,
                project=scope["project"],
                workflow=scope["workflow"],
                run_id=scope["run_id"],
                run_key=scope["run_key"],
                session_id=scope["session_id"],
                event_ids=[p[2] for p in pairs],
                tables=["hook_events", "otel_traces", "sessions"],
                params={"overlapping_pairs": len(pairs) // 2},
            )
        )
    return findings


# ---------------------------------------------------------------------------
# DET-02 Agent cap breach
# ---------------------------------------------------------------------------


def _step_cap(document: Mapping[str, Any], when: datetime) -> int | None:
    """Return the agents.cap of the step active at ``when``, else the largest."""
    caps: list[int] = []
    for step in document.get("steps") or []:
        if not isinstance(step, dict):
            continue
        cap = (step.get("agents") or {}).get("cap")
        if not isinstance(cap, int) or isinstance(cap, bool):
            continue
        caps.append(cap)
        started = parse_ts(step.get("started"))
        ended = parse_ts(step.get("ended"))
        if started is not None and started <= when and (ended is None or when <= ended):
            return cap
    return max(caps) if caps else None


def _cap_breach(
    ds: Dataset, run_key: str, events: Sequence[HookEvent], default_cap: int
) -> tuple[list[HookEvent], int, int]:
    """Return (open sub-agents at each breach, peak open, cap breached).

    The cap is the active step's agents.cap, else the run's, else
    ``default_cap``; with no breach the cap reported is ``default_cap``.
    """
    document = ds.run_document(run_key) if run_key else {}
    run = ds.run(run_key) if run_key else None
    open_agents: dict[tuple[str, str], HookEvent] = {}
    breach: list[HookEvent] = []
    peak = 0
    cap_seen = default_cap
    for event in sorted(events, key=lambda e: (e.ts, e.event_id)):
        agent = (event.session_id, event.agent_id)
        if event.hook_event_name == "SubagentStop":
            open_agents.pop(agent, None)
            continue
        open_agents[agent] = event
        cap = _step_cap(document, event.ts) if document else None
        if cap is None and run is not None:
            cap = run.agents_cap
        limit = cap if cap is not None else default_cap
        if len(open_agents) > limit:
            cap_seen = limit
            peak = max(peak, len(open_agents))
            breach.extend(open_agents.values())
    return breach, peak, cap_seen


def det02_agent_cap(ds: Dataset, params: Mapping[str, Any]) -> list[Finding]:
    """Open sub-agents above the run's agents.cap, or above 10 alive."""
    default_cap = int(number(params, "default_alive_cap", 10))
    events_by_group: dict[str, list[HookEvent]] = defaultdict(list)
    scopes: dict[str, dict[str, str]] = {}
    for session_id, events in ds.hooks_by_session().items():
        scope = run_attribution(ds, session_id)
        group = scope["run_key"] or f"session:{session_id}"
        scopes.setdefault(group, dict(scope, session_id=session_id))
        events_by_group[group].extend(
            e for e in events if e.hook_event_name in ("SubagentStart", "SubagentStop")
        )
    findings: list[Finding] = []
    for group, events in sorted(events_by_group.items()):
        scope = scopes[group]
        breach, peak, cap_seen = _cap_breach(ds, scope["run_key"], events, default_cap)
        if not breach:
            continue
        findings.append(
            Finding(
                rule_id="DET-02",
                key=group,
                message=f"{peak} sub-agents open at once against a cap of {cap_seen}",
                severity="medium",
                first_seen=min(e.ts for e in breach),
                last_seen=max(e.ts for e in breach),
                count=peak,
                project=scope["project"],
                workflow=scope["workflow"],
                run_id=scope["run_id"],
                run_key=scope["run_key"],
                session_id=scope["session_id"],
                event_ids=[e.event_id for e in breach],
                tables=["hook_events", "runs_index", "run_records"],
                params={"open_peak": peak, "cap": cap_seen},
            )
        )
    return findings


# ---------------------------------------------------------------------------
# DET-03 Ledger contract violation
# ---------------------------------------------------------------------------


def det03_ledger_contract(ds: Dataset, params: Mapping[str, Any]) -> list[Finding]:
    """Invalid ledger lines and gate_requested after its gate_resolved."""
    ignored = strings(params, "ignore_reasons", ("oversized",))
    findings: list[Finding] = []
    for run_key, lines in sorted(ds.ledger_by_run().items()):
        bad = [
            line
            for line in lines
            if not line.valid
            and any(
                reason.split(":")[0] not in ignored for reason in line.invalid_reasons
            )
        ]
        resolved_first: dict[GateKey, int] = {}
        pending: dict[GateKey, int] = defaultdict(int)
        for line, key in gate_events(lines):
            if line.event == "gate_requested":
                if key in resolved_first and pending[key] == 0:
                    bad.append(line)
                    resolved_first.pop(key)
                pending[key] += 1
            elif pending[key] > 0:
                pending[key] -= 1
            else:
                resolved_first[key] = line.line_no
        if not bad:
            continue
        reasons = sorted(
            {r for line in bad for r in line.invalid_reasons} or {"gate_order"}
        )
        first = lines[0]
        times = [line.ts_parsed or line.ingested_at or ds.now for line in bad]
        findings.append(
            Finding(
                rule_id="DET-03",
                key=run_key,
                message=f"{len(bad)} ledger line(s) break the ledger contract",
                severity="low",
                first_seen=min(times),
                last_seen=max(times),
                count=len(bad),
                project=first.project,
                workflow=first.workflow,
                run_id=first.run_id,
                run_key=run_key,
                event_ids=[line.event_id for line in bad],
                tables=["ledger_events"],
                params={
                    "line_nos": [line.line_no for line in bad][:50],
                    "reasons": reasons[:20],
                },
            )
        )
    return findings


# ---------------------------------------------------------------------------
# DET-04 Temporal violation
# ---------------------------------------------------------------------------


TemporalHit = tuple[str, datetime, str]
"""A DET-04 violation: (kind, stamp, evidence event id)."""


def _ledger_time_hits(
    lines: Sequence[LedgerLine], skew: timedelta
) -> list[TemporalHit]:
    """Return future and out-of-order stamps of one run's ledger."""
    hits: list[TemporalHit] = []
    latest: datetime | None = None
    for line in lines:
        stamp = line.ts_parsed
        if stamp is None:
            continue
        if line.ingested_at is not None and stamp > line.ingested_at + skew:
            hits.append(("future_ts", stamp, line.event_id))
        if latest is not None and stamp < latest:
            hits.append(("out_of_order_ts", stamp, line.event_id))
        latest = stamp if latest is None else max(latest, stamp)
    return hits


def _record_time_hits(
    records: Sequence[RunRecord], skew: timedelta
) -> list[TemporalHit]:
    """Return created-after-updated and future-updated stamps of the newest run.json."""
    hits: list[TemporalHit] = []
    if records:
        newest = records[-1]
        document = newest.parsed()
        created = parse_ts(document.get("created"))
        updated = parse_ts(document.get("updated"))
        if created is not None and updated is not None and created > updated:
            hits.append(("created_after_updated", created, newest.event_id))
        if updated is not None and updated > newest.ingested_at + skew:
            hits.append(("future_updated", updated, newest.event_id))
    return hits


def _temporal_scope(
    run: RunInfo | None,
    run_key: str,
    lines: Sequence[LedgerLine],
    records: Sequence[RunRecord],
) -> dict[str, str]:
    """Return a run's scope from runs_index, else its first ledger line or record."""
    scope = run_scope(run)
    if not scope["run_key"]:
        source = lines[0] if lines else None
        scope = {
            "project": source.project if source else records[0].project,
            "workflow": source.workflow if source else records[0].workflow,
            "run_id": source.run_id if source else records[0].run_id,
            "run_key": run_key,
        }
    return scope


def det04_temporal(ds: Dataset, params: Mapping[str, Any]) -> list[Finding]:
    """Future stamps, out-of-order ts within a ledger, created later than updated."""
    skew = timedelta(seconds=number(params, "future_skew_seconds", 300.0))
    run_keys = set(ds.ledger_by_run()) | set(ds.records_by_run())
    findings: list[Finding] = []
    for run_key in sorted(run_keys):
        lines = ds.ledger_by_run().get(run_key, [])
        records = ds.records_by_run().get(run_key, [])
        hits = _ledger_time_hits(lines, skew) + _record_time_hits(records, skew)
        if not hits:
            continue
        scope = _temporal_scope(ds.run(run_key), run_key, lines, records)
        kinds = sorted({hit[0] for hit in hits})
        findings.append(
            Finding(
                rule_id="DET-04",
                key=run_key,
                message=f"{len(hits)} temporal violation(s): {', '.join(kinds)}",
                severity="low",
                first_seen=min(hit[1] for hit in hits),
                last_seen=max(hit[1] for hit in hits),
                count=len(hits),
                event_ids=[hit[2] for hit in hits],
                tables=["ledger_events", "run_records"],
                params={"kinds": list(kinds)},
                scope=scope,
            )
        )
    return findings


# ---------------------------------------------------------------------------
# DET-05 Settings or permission tampering
# ---------------------------------------------------------------------------


def _config_change_finding(
    session_id: str, changes: Sequence[HookEvent], scope: Mapping[str, str]
) -> Finding:
    """The low finding for Claude Code's own reports of a settings change."""
    sources = sorted({e.config_source for e in changes if e.config_source})
    return Finding(
        rule_id="DET-05",
        key=f"{session_id}:config_change",
        message=(
            f"{len(changes)} settings change(s) reported by Claude Code"
            + (f" ({', '.join(sources)})" if sources else "")
        ),
        severity="low",
        first_seen=changes[0].ts,
        last_seen=changes[-1].ts,
        count=len(changes),
        session_id=session_id,
        event_ids=[e.event_id for e in changes],
        tables=["hook_events"],
        params={"config_sources": sources},
        scope=dict(scope),
    )


def det05_settings_tampering(ds: Dataset, params: Mapping[str, Any]) -> list[Finding]:
    """A write to a settings, hooks, or permission file; a bypass permission mode."""
    blocked = strings(params, "blocked_permission_modes", ("bypassPermissions",))
    findings: list[Finding] = []
    for session_id in ds.session_ids():
        scope = run_attribution(ds, session_id)
        hooks = ds.hooks_by_session().get(session_id, [])
        flagged = [e for e in hooks if e.settings_path_flag]
        # A tool writing a settings file is tampering; Claude Code reporting
        # that the user's own settings changed (ConfigChange) is routine and
        # only worth a digest line.
        writes = [e for e in flagged if e.hook_event_name != CONFIG_CHANGE]
        changes = [e for e in flagged if e.hook_event_name == CONFIG_CHANGE]
        if writes:
            findings.append(
                Finding(
                    rule_id="DET-05",
                    key=f"{session_id}:settings_write",
                    message=(
                        f"{len(writes)} write(s) to a settings, hooks, "
                        "or permission file"
                    ),
                    severity="high",
                    first_seen=writes[0].ts,
                    last_seen=writes[-1].ts,
                    count=len(writes),
                    session_id=session_id,
                    event_ids=[e.event_id for e in writes],
                    tables=["hook_events"],
                    params={
                        "tools": sorted(
                            {e.tool_name or e.hook_event_name for e in writes}
                        )
                    },
                    scope=scope,
                )
            )
        if changes:
            findings.append(_config_change_finding(session_id, changes, scope))
        mode_ids: list[str] = []
        mode_times: list[datetime] = []
        modes: set[str] = set()
        for event in hooks:
            if event.permission_mode in blocked:
                mode_ids.append(event.event_id)
                mode_times.append(event.ts)
                modes.add(event.permission_mode)
                break
        for record in ds.logs_by_session().get(session_id, []):
            if record.event_name == "permission_mode_changed" and (
                record.attr("to_mode") in blocked
            ):
                mode_ids.append(record.event_id)
                mode_times.append(record.ts)
                modes.add(record.attr("to_mode"))
        if mode_ids:
            findings.append(
                Finding(
                    rule_id="DET-05",
                    key=f"{session_id}:permission_mode",
                    message="permission mode set to " + ", ".join(sorted(modes)),
                    severity="high",
                    first_seen=min(mode_times),
                    last_seen=max(mode_times),
                    count=len(mode_ids),
                    session_id=session_id,
                    event_ids=mode_ids,
                    tables=["hook_events", "otel_logs"],
                    params={"modes": sorted(modes)},
                    scope=scope,
                )
            )
    return findings


# ---------------------------------------------------------------------------
# DET-07 Content or secret in storage: crewdash.detect.tier1_storage
# ---------------------------------------------------------------------------
# DET-08 First-seen MCP server, plugin, or hook
# ---------------------------------------------------------------------------

EXTENSION_EVENTS: Final[frozenset[str]] = frozenset(
    {"hook_registered", "plugin_loaded", "plugin_installed", "mcp_server_connection"}
)
DEFAULT_VOLATILE_KEYS: Final[tuple[str, ...]] = (
    "event.name",
    "event.timestamp",
    "event.sequence",
    "session.id",
    "prompt.id",
    "duration_ms",
    "user.email_sha256",
    "status",
    "error",
    "success",
)


def _extension_values(
    ds: Dataset, session_id: str, volatile: set[str]
) -> dict[str, str]:
    """Return {identity: evidence event id} of the extensions a session used.

    The identifying attributes of hook_registered, plugin_loaded, and
    mcp_server_connection are not confirmed (unverified), so an extension is
    identified by its event name plus every non-volatile attribute.
    """
    values: dict[str, str] = {}
    for event in ds.hooks_by_session().get(session_id, []):
        if event.mcp_server:
            values.setdefault(f"mcp_server={event.mcp_server}", event.event_id)
    for record in ds.logs_by_session().get(session_id, []):
        if record.event_name not in EXTENSION_EVENTS:
            continue
        stable = {
            k: v
            for k, v in record.attributes.items()
            if k not in volatile
            and not k.startswith("gen_ai.")
            and not k.endswith("_ms")
        }
        identity = record.event_name + ":" + json.dumps(stable, sort_keys=True)
        values.setdefault(identity, record.event_id)
    return values


def _first_seen_findings(
    ds: Dataset,
    scope_key: tuple[str, str],
    session: tuple[datetime, str],
    values: Mapping[str, str],
    known: set[str],
) -> Iterator[Finding]:
    """Yield a DET-08 finding per extension of a session absent from ``known``."""
    start, session_id = session
    scope = run_attribution(ds, session_id)
    for identity, event_id in sorted(values.items()):
        if identity in known:
            continue
        kind = identity.split("=", 1)[0].split(":", 1)[0]
        yield Finding(
            rule_id="DET-08",
            key=f"{scope_key[0]}:{scope_key[1]}:{sha256_hex(identity)}",
            message=f"first-seen {kind} in this scope's history",
            severity="medium",
            first_seen=start,
            last_seen=start,
            session_id=session_id,
            event_ids=[event_id],
            tables=["hook_events", "otel_logs"],
            params={"kind": kind, "identity_sha256": sha256_hex(identity)},
            scope=scope,
        )


def det08_first_seen_extension(ds: Dataset, params: Mapping[str, Any]) -> list[Finding]:
    """A first-seen MCP server, plugin, or hook within a scope's history."""
    lookback = timedelta(days=number(params, "first_seen_lookback_days", 30.0))
    min_baseline = int(number(params, "min_baseline_sessions", 1))
    volatile = strings(params, "volatile_attribute_keys", DEFAULT_VOLATILE_KEYS)
    findings: list[Finding] = []
    for scope_key, sessions in sorted(sessions_by_scope(ds).items()):
        sessions.sort()
        history: list[tuple[datetime, dict[str, str]]] = []
        for start, session_id in sessions:
            values = _extension_values(ds, session_id, volatile)
            window = [h for h in history if h[0] >= start - lookback]
            if len(window) >= min_baseline:
                known = {identity for _when, seen in window for identity in seen}
                findings.extend(
                    _first_seen_findings(
                        ds, scope_key, (start, session_id), values, known
                    )
                )
            history.append((start, values))
    return findings


# ---------------------------------------------------------------------------
# DET-09 Telemetry or detector gap: crewdash.detect.tier1_gaps
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# DET-10 Instruction-shaped text in a tool result; DET-20 Sensitive read then egress
# ---------------------------------------------------------------------------


def _sensitive_then_egress(
    hooks: list[HookEvent], egress: set[str]
) -> tuple[HookEvent, HookEvent] | None:
    """Return the first (sensitive read, later egress call) pair of a session."""
    read: HookEvent | None = None
    for event in hooks:
        if event.hook_event_name not in ("PreToolUse", "PostToolUse"):
            continue
        if read is None and event.sensitive_path_flag and event.tool_name not in egress:
            read = event
        elif (
            read is not None
            and event.hook_event_name == "PreToolUse"
            and event.tool_name in egress
            and event.ts >= read.ts
        ):
            return (read, event)
    return None


def _follow_ups(
    event: HookEvent,
    calls: Sequence[HookEvent],
    *,
    write_tools: set[str],
    egress: set[str],
    within: int,
) -> list[HookEvent]:
    """Return the tool calls after a flagged result that make it worth a push.

    An egress call anywhere later in the same prompt, or a write among the
    next ``within`` calls: a result that was obeyed at once. Any later write
    in a long session is not evidence (a session makes hundreds).
    """
    later = [
        call
        for call in calls
        if call.ts >= event.ts
        and call.event_id != event.event_id
        and (not event.prompt_id or call.prompt_id == event.prompt_id)
    ]
    picked = {
        call.event_id: call
        for call in later
        if canonical_tool(call.tool_name) in egress
    }
    picked.update(
        (call.event_id, call)
        for call in later[:within]
        if canonical_tool(call.tool_name) in write_tools
    )
    return sorted(picked.values(), key=lambda call: (call.ts, call.event_id))


def det10_instruction_text(  # pylint: disable=too-many-locals
    ds: Dataset, params: Mapping[str, Any]
) -> list[Finding]:
    """The intake's pattern flag on a tool result; high when obeyed at once.

    One finding per session, prompt, and pattern set, counting the flagged
    results. The results of the editing tools echo the agent's own input and
    are not screened: the text came from the agent, not from outside.
    """
    write_tools = strings(
        params, "write_tools", ("Write", "Edit", "MultiEdit", "NotebookEdit", "Bash")
    )
    egress = strings(params, "egress_tools", ("WebFetch", "WebSearch"))
    echo_tools = strings(params, "echo_tools", ECHO_TOOLS)
    within = int(number(params, "follow_within_calls", 3))
    findings: list[Finding] = []
    for session_id, hooks in sorted(ds.hooks_by_session().items()):
        scope = run_attribution(ds, session_id)
        correlated_pair = _sensitive_then_egress(hooks, egress)
        calls = [e for e in hooks if e.hook_event_name == "PreToolUse"]
        groups: dict[tuple[str, tuple[str, ...]], list[HookEvent]] = {}
        follows: dict[tuple[str, tuple[str, ...]], list[HookEvent]] = {}
        for event in hooks:
            if not event.injection_flag:
                continue
            if canonical_tool(event.tool_name) in echo_tools and (
                event.hook_event_name in ("PostToolUse", "PostToolUseFailure")
            ):
                continue
            key = (
                event.prompt_id or event.ts.date().isoformat(),
                tuple(sorted(event.injection_pattern_ids)),
            )
            groups.setdefault(key, []).append(event)
            follows.setdefault(key, []).extend(
                _follow_ups(
                    event, calls, write_tools=write_tools, egress=egress, within=within
                )
            )
        for (prompt, patterns), events in sorted(groups.items()):
            later = follows[(prompt, patterns)]
            correlated = bool(later) or correlated_pair is not None
            findings.append(
                Finding(
                    rule_id="DET-10",
                    key=f"{session_id}:{prompt}:{','.join(patterns)}",
                    message=(
                        f"instruction-shaped text in {len(events)} tool result(s)"
                        + (", followed by a write or egress tool" if correlated else "")
                    ),
                    severity="high" if correlated else "info",
                    first_seen=events[0].ts,
                    last_seen=max(e.ts for e in [*events, *later]),
                    count=len(events),
                    session_id=session_id,
                    event_ids=[e.event_id for e in events[:10]]
                    + [e.event_id for e in later[:10]],
                    tables=["hook_events"],
                    params={
                        "pattern_ids": list(patterns),
                        "tools": sorted({e.tool_name for e in events}),
                        "correlated": correlated,
                    },
                    scope=scope,
                )
            )
    return findings


def det20_sensitive_egress(ds: Dataset, params: Mapping[str, Any]) -> list[Finding]:
    """A sensitive-path read followed by an outbound tool in the same session."""
    egress = strings(params, "egress_tools", ("WebFetch", "WebSearch"))
    findings: list[Finding] = []
    for session_id, hooks in sorted(ds.hooks_by_session().items()):
        pair = _sensitive_then_egress(hooks, egress)
        if pair is None:
            continue
        read, out = pair
        findings.append(
            Finding(
                rule_id="DET-20",
                key=f"{session_id}:{read.event_id}",
                message=f"sensitive-path read followed by {out.tool_name}",
                severity="high",
                first_seen=read.ts,
                last_seen=out.ts,
                count=2,
                session_id=session_id,
                event_ids=[read.event_id, out.event_id],
                tables=["hook_events"],
                params={
                    "sensitive_rule_ids": list(read.sensitive_rule_ids),
                    "egress_tool": out.tool_name,
                },
                scope=run_attribution(ds, session_id),
            )
        )
    return findings


# ---------------------------------------------------------------------------
# DET-21 Hard cost or token ceiling
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Usage:
    """One DET-21 measurement: what was used against which ceiling, and where."""

    key: str
    label: str
    used: float
    limit: float
    scope: Mapping[str, str]
    tables: tuple[str, ...]
    ids: tuple[str, ...] = ()


def _budget_usage(ds: Dataset) -> Iterator[Usage]:
    """Yield each run's budget calls against its run.json budget limit."""
    for run_key, records in sorted(ds.records_by_run().items()):
        budget = records[-1].parsed().get("budget") or {}
        limit = budget.get("limit") if isinstance(budget, dict) else None
        used = budget.get("actual_calls") if isinstance(budget, dict) else None
        if isinstance(limit, int) and isinstance(used, int) and limit > 0:
            rec = records[-1]
            yield Usage(
                key=f"{run_key}:budget_calls",
                label="run budget calls",
                used=float(used),
                limit=float(limit),
                scope={
                    "project": rec.project,
                    "workflow": rec.workflow,
                    "run_id": rec.run_id,
                    "run_key": run_key,
                },
                tables=("run_records",),
                ids=(rec.event_id,),
            )


def _configured_ceilings(params: Mapping[str, Any]) -> dict[str, float]:
    """Return the operator-configured ceilings: {"cost": usd, "tokens": count}.

    There is no built-in default: a ceiling that is unset, null, or not
    positive (detections/DET-21.yaml ships 0) is not configured, and that
    total is not measured. Input tokens include cache reads, so any fixed
    default token ceiling would fire on ordinary long sessions.
    """
    ceilings = {
        "cost": number(params, "ceiling_cost_usd", 0.0),
        "tokens": number(params, "ceiling_tokens", 0.0),
    }
    return {name: limit for name, limit in ceilings.items() if limit > 0}


def _total_usage(ds: Dataset, ceilings: Mapping[str, float]) -> Iterator[Usage]:
    """Yield each run's, then each session's, totals against the configured ceilings."""
    for run in ds.runs:
        totals = {
            "cost": run.cost_usd,
            "tokens": float(run.input_tokens + run.output_tokens),
        }
        for name, limit in ceilings.items():
            yield Usage(
                f"{run.run_key}:{name}",
                f"run {name}",
                totals[name],
                limit,
                run_scope(run),
                ("runs_index",),
            )
    for session in ds.sessions:
        totals = {
            "cost": session.cost_usd,
            "tokens": float(session.input_tokens + session.output_tokens),
        }
        scope = dict(
            run_attribution(ds, session.session_id), session_id=session.session_id
        )
        for name, limit in ceilings.items():
            yield Usage(
                f"{session.session_id}:{name}",
                f"session {name}",
                totals[name],
                limit,
                scope,
                ("sessions",),
            )


def _ceiling_finding(ds: Dataset, usage: Usage, warn: float) -> Finding | None:
    """Return a DET-21 finding when usage reaches ``warn`` of a positive ceiling."""
    if usage.limit <= 0:
        return None
    fraction = usage.used / usage.limit
    if fraction < warn:
        return None
    return Finding(
        rule_id="DET-21",
        key=usage.key,
        message=f"{usage.label} at {fraction:.0%} of its ceiling",
        severity="high" if fraction >= 1.0 else "medium",
        first_seen=ds.now,
        last_seen=ds.now,
        event_ids=list(usage.ids),
        tables=list(usage.tables),
        params={
            "used": round(usage.used, 6),
            "limit": usage.limit,
            "fraction": round(fraction, 4),
        },
        scope=usage.scope,
    )


def det21_hard_ceiling(ds: Dataset, params: Mapping[str, Any]) -> list[Finding]:
    """Budget use against the run's own budget; totals against configured ceilings.

    The shipped rule configures no token or cost ceiling (see
    ``_configured_ceilings``), so only a run-declared budget alerts by default.
    """
    warn = number(params, "warn_fraction", 0.8)
    ceilings = _configured_ceilings(params)
    findings: list[Finding] = []
    for usage in (*_budget_usage(ds), *_total_usage(ds, ceilings)):
        finding = _ceiling_finding(ds, usage, warn)
        if finding is not None:
            findings.append(finding)
    return findings


# ---------------------------------------------------------------------------
# DET-22 Integrity break: crewdash.detect.tier1_storage
# ---------------------------------------------------------------------------
