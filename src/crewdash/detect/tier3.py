"""Tier 3 detectors: sequence and conformance, run when a step, sub-agent, or
session closes.

The engine calls these when a close event arrives; each detector scores every
scope in the window, and stable finding keys make re-scoring idempotent. The
sub-agent tool is matched as both ``Agent`` and its alias ``Task``.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from crewdash.detect import stats
from crewdash.detect.model import (
    Dataset,
    Finding,
    LedgerLine,
    ToolCall,
    canonical_tool,
    run_attribution,
    run_scope,
    sessions_by_scope,
)
from crewdash.detect.params import number, strings


def _token(call: ToolCall) -> tuple[str, str]:
    """Return the (tool, args hash) identity of a call; Task counts as Agent."""
    return (canonical_tool(call.tool_name), call.args_hash)


def _cycle_at(
    tokens: Sequence[tuple[str, str]], max_period: int, min_repeats: int, min_calls: int
) -> tuple[int, int] | None:
    """Return (period, repeats) of a cycle ending at the last token, if any."""
    for period in range(1, max_period + 1):
        if len(tokens) < period * min_repeats:
            break
        block = list(tokens[-period:])
        if any(not args for _tool, args in block):
            continue
        repeats = 1
        while (repeats + 1) * period <= len(tokens) and list(
            tokens[-(repeats + 1) * period : len(tokens) - repeats * period]
        ) == block:
            repeats += 1
        if repeats >= min_repeats and repeats * period >= min_calls:
            if period > 1 and len(set(block)) == 1:
                continue
            return (period, repeats)
    return None


@dataclass(frozen=True)
class LoopLimits:
    """DET-15 thresholds, read once from the rule params."""

    repeat: int = 6
    max_period: int = 4
    recent: int = 20
    window: timedelta = timedelta(hours=1)
    min_repeats: int = 3
    min_calls: int = 6

    @classmethod
    def from_params(cls, params: Mapping[str, Any]) -> LoopLimits:
        """Return the limits of ``params``, defaults filling unset keys."""
        return cls(
            repeat=int(number(params, "repeat_threshold", 6)),
            max_period=int(number(params, "max_cycle_period", 4)),
            recent=int(number(params, "recent_calls", 20)),
            window=timedelta(seconds=number(params, "session_window_seconds", 3600.0)),
            min_repeats=int(number(params, "min_cycle_repeats", 3)),
            min_calls=int(number(params, "min_cycle_calls", 6)),
        )


def _repeat_hits(
    calls: Sequence[ToolCall], limits: LoopLimits
) -> tuple[list[ToolCall], str]:
    """Return the first run of one (tool, args) repeated within the window."""
    groups: dict[tuple[str, str], list[ToolCall]] = defaultdict(list)
    for call in calls:
        if call.args_hash:
            groups[_token(call)].append(call)
    for token, same in groups.items():
        for i, first in enumerate(same):
            j = i
            while j < len(same) and same[j].ts - first.ts <= limits.window:
                j += 1
            if j - i >= limits.repeat:
                if j > i:
                    return (
                        list(same[i:j]),
                        f"{token[0]} repeated {j - i} times with the same args",
                    )
                break
    return ([], "")


def _cycle_hits(
    calls: Sequence[ToolCall], limits: LoopLimits
) -> tuple[list[ToolCall], str]:
    """Return the first short repeating cycle among the recent calls."""
    tokens = [_token(c) for c in calls]
    for end in range(1, len(tokens) + 1):
        found = _cycle_at(
            tokens[max(0, end - limits.recent) : end],
            limits.max_period,
            limits.min_repeats,
            limits.min_calls,
        )
        if found is not None:
            period, repeats = found
            return (
                list(calls[end - period * repeats : end]),
                f"cycle of period {period} repeated {repeats} times",
            )
    return ([], "")


def det15_runaway_loop(ds: Dataset, params: Mapping[str, Any]) -> list[Finding]:
    """The same (tool, args hash) six times in a window, or a short repeating cycle."""
    limits = LoopLimits.from_params(params)
    findings: list[Finding] = []
    for session_id in ds.session_ids():
        streams: dict[str, list[ToolCall]] = defaultdict(list)
        for call in ds.tool_calls(session_id):
            streams[call.agent_id].append(call)
        for agent_id, calls in sorted(streams.items()):
            hits, reason = _repeat_hits(calls, limits)
            if not hits:
                hits, reason = _cycle_hits(calls, limits)
            if not hits:
                continue
            findings.append(
                Finding(
                    rule_id="DET-15",
                    key=f"{session_id}:{agent_id}",
                    message=reason,
                    severity="medium",
                    first_seen=hits[0].ts,
                    last_seen=hits[-1].ts,
                    count=len(hits),
                    session_id=session_id,
                    agent_id=agent_id,
                    event_ids=[c.event_id for c in hits],
                    tables=["hook_events"],
                    params={"calls": len(hits)},
                    scope=run_attribution(ds, session_id),
                )
            )
    return findings


def _transitions(calls: Sequence[ToolCall]) -> list[tuple[str, str]]:
    """Return the consecutive tool-to-tool transitions of one call stream."""
    names = [canonical_tool(c.tool_name) for c in calls]
    return list(zip(names, names[1:]))


def det16_rare_transition(  # pylint: disable=too-many-locals
    ds: Dataset, params: Mapping[str, Any]
) -> list[Finding]:
    """First-seen transitions (info) until 30 sessions; then rare Markov ones (low)."""
    min_sessions = int(number(params, "min_sessions", 30))
    min_baseline = int(number(params, "min_baseline_sessions", 1))
    smoothing = number(params, "smoothing", 1.0)
    p_min = number(params, "p_min", 0.01)
    findings: list[Finding] = []
    for sessions in sessions_by_scope(ds, need_calls=True).values():
        sessions.sort()
        counts: dict[tuple[str, str], int] = defaultdict(int)
        tools: set[str] = set()
        for index, (start, session_id) in enumerate(sessions):
            calls = ds.tool_calls(session_id)
            current = _transitions(calls)
            if index >= min_baseline:
                if index < min_sessions:
                    novel = sorted({t for t in current if t not in counts})
                    severity = "info"
                else:
                    vocabulary = len(tools | {c.tool_name for c in calls})
                    novel = sorted(
                        {
                            t
                            for t in current
                            if stats.markov_probability(
                                counts, vocabulary, t[0], t[1], smoothing
                            )
                            < p_min
                        }
                    )
                    severity = "low"
                if novel:
                    findings.append(
                        Finding(
                            rule_id="DET-16",
                            key=session_id,
                            message=(
                                f"{len(novel)} rare tool transition(s): "
                                + ", ".join(f"{a}->{b}" for a, b in novel[:5])
                            ),
                            severity=severity,
                            first_seen=start,
                            last_seen=calls[-1].ts if calls else start,
                            count=len(novel),
                            session_id=session_id,
                            event_ids=[c.event_id for c in calls][:20],
                            tables=["hook_events", "otel_logs", "sessions"],
                            params={
                                "transitions": [f"{a}->{b}" for a, b in novel[:20]],
                                "prior_sessions": index,
                            },
                            scope=run_attribution(ds, session_id),
                        )
                    )
            for transition in current:
                counts[transition] += 1
            tools.update(canonical_tool(c.tool_name) for c in calls)
    return findings


def _declared_steps(document: Mapping[str, Any]) -> list[str]:
    """Return a run.json's declared step ids, else step-01..NN from steps_declared."""
    declared = [
        str(step.get("id"))
        for step in document.get("steps") or []
        if isinstance(step, dict) and step.get("id")
    ]
    steps_declared = ((document.get("run") or {}).get("workflow") or {}).get(
        "steps_declared"
    )
    if not declared and isinstance(steps_declared, int) and steps_declared > 0:
        declared = [f"step-{n:02d}" for n in range(1, steps_declared + 1)]
    return declared


def _deviations(
    lines: Sequence[LedgerLine], observed: Sequence[LedgerLine], declared: list[str]
) -> list[tuple[str, str]]:
    """Return (deviation, evidence id) pairs: repeated, undeclared, skipped steps."""
    deviations: list[tuple[str, str]] = []
    started: list[str] = []
    for line in observed:
        if line.step in started and started[-1] != line.step:
            deviations.append((f"repeated {line.step}", line.event_id))
        started.append(line.step)
    # Any line of a step shows it ran: real ledgers sometimes omit step_start.
    seen: dict[str, str] = {}
    for line in lines:
        if line.step and line.step != "run":
            seen.setdefault(line.step, line.event_id)
    for step, event_id in seen.items():
        if step not in declared:
            deviations.append((f"undeclared {step}", event_id))
    reached = [declared.index(s) for s in seen if s in declared]
    if reached:
        for index in range(max(reached)):
            if declared[index] not in seen:
                deviations.append((f"skipped {declared[index]}", ""))
    return deviations


def det17_conformance(ds: Dataset, params: Mapping[str, Any]) -> list[Finding]:
    """Observed steps against the declared order: undeclared, repeated, skipped."""
    del params
    findings: list[Finding] = []
    for run_key, lines in sorted(ds.ledger_by_run().items()):
        declared = _declared_steps(ds.run_document(run_key))
        if not declared:
            continue
        observed = [
            line for line in lines if line.event == "step_start" and line.step != "run"
        ]
        deviations = _deviations(lines, observed, declared)
        if not deviations:
            continue
        first = lines[0]
        times = [line.ts_parsed for line in observed if line.ts_parsed is not None]
        findings.append(
            Finding(
                rule_id="DET-17",
                key=run_key,
                message="conformance deviation: "
                + ", ".join(sorted({d[0] for d in deviations}))[:440],
                severity="low",
                first_seen=min(times) if times else ds.now,
                last_seen=max(times) if times else ds.now,
                count=len(deviations),
                project=first.project,
                workflow=first.workflow,
                run_id=first.run_id,
                run_key=run_key,
                event_ids=[d[1] for d in deviations if d[1]],
                tables=["ledger_events", "run_records"],
                params={"deviations": sorted({d[0] for d in deviations})[:30]},
                scope=run_scope(ds.run(run_key)),
            )
        )
    return findings


def det18_denial_burst(  # pylint: disable=too-many-locals
    ds: Dataset, params: Mapping[str, Any]
) -> list[Finding]:
    """PermissionDenied hooks and tool_decision rejects clustered in a session."""
    burst = int(number(params, "burst_count", 3))
    window = timedelta(seconds=number(params, "burst_window_seconds", 120.0))
    rejects = strings(params, "reject_decisions", ("reject",))
    findings: list[Finding] = []
    for session_id in ds.session_ids():
        denials: dict[str, tuple[datetime, str]] = {}
        for event in ds.hooks_by_session().get(session_id, []):
            if event.hook_event_name == "PermissionDenied":
                denials.setdefault(
                    event.tool_use_id or event.event_id, (event.ts, event.event_id)
                )
        for record in ds.logs_by_session().get(session_id, []):
            if (
                record.event_name == "tool_decision"
                and record.attr("decision") in rejects
            ):
                denials.setdefault(
                    record.attr("tool_use_id") or record.event_id,
                    (record.ts, record.event_id),
                )
        ordered = sorted(denials.values())
        best: list[tuple[datetime, str]] = []
        for i, (start, _event_id) in enumerate(ordered):
            j = i
            while j < len(ordered) and ordered[j][0] - start <= window:
                j += 1
            if j - i > len(best):
                best = ordered[i:j]
        if len(best) < burst:
            continue
        findings.append(
            Finding(
                rule_id="DET-18",
                key=f"{session_id}:{best[0][1]}",
                message=f"{len(best)} permission denials within "
                f"{int(window.total_seconds())} s",
                severity="medium",
                first_seen=best[0][0],
                last_seen=best[-1][0],
                count=len(best),
                session_id=session_id,
                event_ids=[item[1] for item in best],
                tables=["hook_events", "otel_logs"],
                params={"denials": len(best)},
                scope=run_attribution(ds, session_id),
            )
        )
    return findings
