"""Tier 2 detectors: baselines run on an interval (every 5 minutes; DET-23 weekly).

Baselines compare a run with the same workflow's earlier runs: the runs of
the last ``baseline_days`` (7) or, when that gives fewer, the last
``baseline_runs`` (20). With fewer than ``cold_start_runs`` (8) earlier runs a
rule uses its fixed defaults instead (cold start). The score is the
modified z-score ``(x - median) / (1.4826 * MAD)`` against 3.5, with a scale
floor, plus EWMA and CUSUM over the run series for slow drift.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from crewdash.common import gates
from crewdash.detect import stats
from crewdash.detect.model import (
    Dataset,
    Finding,
    HookEvent,
    LedgerLine,
    RunInfo,
    run_attribution,
    run_scope,
)
from crewdash.detect.params import number


def run_start(ds: Dataset, run: RunInfo) -> datetime | None:
    """Return a run's start: runs_index.started, else its first ledger stamp."""
    if run.started is not None:
        return run.started
    stamps = [
        line.ts_parsed
        for line in ds.ledger_by_run().get(run.run_key, [])
        if line.ts_parsed is not None
    ]
    return min(stamps) if stamps else None


def runs_by_workflow(
    ds: Dataset,
) -> dict[tuple[str, str], list[tuple[datetime, RunInfo]]]:
    """Return each workflow's runs ordered by start (runs without a start skipped)."""
    out: dict[tuple[str, str], list[tuple[datetime, RunInfo]]] = defaultdict(list)
    for run in ds.runs:
        start = run_start(ds, run)
        if start is not None and start <= ds.now:
            out[(run.project, run.workflow)].append((start, run))
    for runs in out.values():
        runs.sort(key=lambda item: (item[0], item[1].run_key))
    return dict(out)


def prior_window(
    runs: Sequence[tuple[datetime, RunInfo]], index: int, params: Mapping[str, Any]
) -> list[RunInfo]:
    """Return the baseline runs before ``runs[index]``."""
    start = runs[index][0]
    earlier = [run for _when, run in runs[:index]]
    days = number(params, "baseline_days", 7.0)
    count = int(number(params, "baseline_runs", 20))
    recent = [run for when, run in runs[:index] if when >= start - timedelta(days=days)]
    return recent if len(recent) >= count else earlier[-count:]


def _run_tool_stats(ds: Dataset, run_key: str) -> dict[str, float]:
    """Return tool calls, failures, API errors, and StopFailures of a run's sessions."""
    calls = failures = api_errors = stop_failures = 0
    for session in ds.sessions:
        if session.run_key != run_key:
            continue
        tool_calls = ds.tool_calls(session.session_id)
        calls += len(tool_calls)
        failures += sum(1 for call in tool_calls if call.failed)
        api_errors += sum(
            1
            for r in ds.logs_by_session().get(session.session_id, [])
            if r.event_name == "api_error"
        )
        stop_failures += sum(
            1
            for e in ds.hooks_by_session().get(session.session_id, [])
            if e.hook_event_name == "StopFailure"
        )
    return {
        "calls": float(calls),
        "failures": float(failures),
        "api_errors": float(api_errors),
        "stop_failures": float(stop_failures),
    }


def _item_attempts(lines: Sequence[LedgerLine]) -> tuple[int, int]:
    """Return (attempts, distinct work items) of a run's ledger.

    The definition of Efficiency.retry_amplification in contracts/api.openapi.yaml
    ("attempts / distinct items (retry and item_complete ledger lines)"):
    attempts are the run's item_complete lines plus its retry lines; a distinct
    item is one (node, detail.queue_idx) among the item_complete lines, and an
    item_complete line without a queue_idx counts as an item of its own.
    """
    done: set[str] = set()
    retries: set[str] = set()
    keyed: set[tuple[str, str]] = set()
    unkeyed: set[str] = set()
    for line in lines:
        if line.event == "retry":
            retries.add(line.event_id)
        elif line.event == "item_complete":
            done.add(line.event_id)
            detail = line.detail_object()
            if "queue_idx" in detail:
                keyed.add((line.node, json.dumps(detail["queue_idx"], sort_keys=True)))
            else:
                unkeyed.add(line.event_id)
    return len(done) + len(retries), len(keyed) + len(unkeyed)


def _ledger_counts(lines: Sequence[LedgerLine]) -> dict[str, float]:
    """Return the error count, item attempts, and distinct items of a run's ledger."""
    attempts, items = _item_attempts(lines)
    return {
        "errors": float(sum(1 for line in lines if line.event == "error")),
        "attempts": float(attempts),
        "items": float(items),
    }


Metric = Callable[[RunInfo], float | None]
"""One per-run figure; None when the run has nothing to score."""


@dataclass(frozen=True)
class Baseline:
    """What a baseline rule scores: its metrics, MAD floors, and cold-start test."""

    rule_id: str
    metrics: Mapping[str, Metric]
    floors: Mapping[str, Mapping[str, float]]
    cold_start: Callable[[str, float, RunInfo], bool]


@dataclass(frozen=True)
class Scoring:
    """The shared Tier 2 scoring params: z threshold, cold start, EWMA, CUSUM."""

    threshold: float = 3.5
    min_runs: int = 8
    lam: float = 0.3
    width: float = 3.0
    cusum_k: float = 0.5
    cusum_h: float = 5.0

    @classmethod
    def from_params(cls, params: Mapping[str, Any]) -> Scoring:
        """Return the scoring params of a rule, defaults filling unset keys."""
        return cls(
            threshold=number(params, "modified_z_threshold", 3.5),
            min_runs=int(number(params, "cold_start_runs", 8)),
            lam=number(params, "ewma_lambda", 0.3),
            width=number(params, "ewma_width", 3.0),
            cusum_k=number(params, "cusum_k", 0.5),
            cusum_h=number(params, "cusum_h", 5.0),
        )

    def drifting(self, series: Sequence[float]) -> bool:
        """Return True when EWMA or CUSUM over the score series crosses its limit."""
        return (
            stats.ewma(series, self.lam) > stats.ewma_limit(self.lam, self.width)
            or stats.cusum(series, self.cusum_k) > self.cusum_h
        )


def _run_reasons(
    spec: Baseline,
    scoring: Scoring,
    run: RunInfo,
    prior: Sequence[RunInfo],
    series: dict[str, list[float]],
) -> tuple[list[str], dict[str, float]]:
    """Return (reasons, observed values) of one run against its prior runs."""
    reasons: list[str] = []
    observed: dict[str, float] = {}
    for name, metric in spec.metrics.items():
        value = metric(run)
        if value is None:
            continue
        observed[name] = round(value, 6)
        history = [v for v in (metric(p) for p in prior) if v is not None]
        if len(history) < scoring.min_runs:
            if spec.cold_start(name, value, run):
                reasons.append(f"{name} above its cold-start default")
            continue
        score = stats.modified_z(value, history, **spec.floors.get(name, {}))
        series[name].append(score)
        if score > scoring.threshold:
            reasons.append(f"{name} modified z {min(score, 999.0):.1f}")
        elif score > 0 and scoring.drifting(series[name]):
            reasons.append(f"{name} drifting (EWMA/CUSUM)")
    return reasons, observed


def _baseline_findings(
    ds: Dataset, params: Mapping[str, Any], spec: Baseline
) -> list[Finding]:
    """Score every run's metrics against its workflow baseline."""
    scoring = Scoring.from_params(params)
    findings: list[Finding] = []
    for runs in runs_by_workflow(ds).values():
        series: dict[str, list[float]] = defaultdict(list)
        for index, (start, run) in enumerate(runs):
            prior = prior_window(runs, index, params)
            reasons, observed = _run_reasons(spec, scoring, run, prior, series)
            if not reasons:
                continue
            findings.append(
                Finding(
                    rule_id=spec.rule_id,
                    key=run.run_key,
                    message="; ".join(reasons)[:480],
                    severity="medium",
                    first_seen=start,
                    last_seen=run.last_event_at or run.ended or start,
                    count=len(reasons),
                    event_ids=[
                        line.event_id
                        for line in ds.ledger_by_run().get(run.run_key, [])
                    ][-5:],
                    tables=["runs_index", "agg_hourly", "otel_logs", "hook_events"],
                    params={"observed": str(observed), "baseline_runs": len(prior)},
                    scope=run_scope(run),
                )
            )
    return findings


def det11_cost_spike(ds: Dataset, params: Mapping[str, Any]) -> list[Finding]:
    """Per-run token and cost totals against the workflow baseline."""
    floor = number(params, "sigma_floor_fraction", 0.05)
    max_tokens = number(params, "cold_start_max_tokens", 2_000_000.0)
    max_cost = number(params, "cold_start_max_cost_usd", 20.0)

    def tokens(run: RunInfo) -> float | None:
        total = run.input_tokens + run.output_tokens
        return float(total) if total > 0 else None

    def cost(run: RunInfo) -> float | None:
        return run.cost_usd if run.cost_usd > 0 else None

    def cold(name: str, value: float, _run: RunInfo) -> bool:
        return value > (max_tokens if name == "tokens" else max_cost)

    findings = _baseline_findings(
        ds,
        params,
        Baseline(
            rule_id="DET-11",
            metrics={"tokens": tokens, "cost_usd": cost},
            floors={
                "tokens": {"floor_fraction": floor},
                "cost_usd": {"floor_fraction": floor},
            },
            cold_start=cold,
        ),
    )
    findings.extend(
        _session_spend_findings(ds, number(params, "session_cost_per_day_usd", 100.0))
    )
    return findings


def _session_spend_findings(ds: Dataset, per_day: float) -> list[Finding]:
    """A session spending more than ``per_day`` US dollars a day, from its
    telemetry cost over the time it has been open (a day at least)."""
    findings: list[Finding] = []
    for session in ds.sessions:
        if session.cost_usd <= 0 or session.started_at is None:
            continue
        end = session.ended_at or session.last_event_at or ds.now
        days = max((end - session.started_at).total_seconds() / 86400.0, 1.0)
        rate = session.cost_usd / days
        if rate <= per_day:
            continue
        findings.append(
            Finding(
                rule_id="DET-11",
                key=f"{session.session_id}:spend",
                message=f"session spending {rate:.0f} USD a day over {days:.1f} day(s)",
                severity="medium",
                first_seen=session.started_at,
                last_seen=end,
                session_id=session.session_id,
                tables=["sessions"],
                params={
                    "cost_usd": round(session.cost_usd, 2),
                    "days": round(days, 2),
                    "usd_per_day": round(rate, 2),
                    "limit_usd_per_day": per_day,
                },
                scope=dict(
                    run_attribution(ds, session.session_id),
                    session_id=session.session_id,
                ),
            )
        )
    return findings


@dataclass
class RunFigures:
    """Tool, error, and work-item figures per run, computed once (DET-12)."""

    ds: Dataset
    cache: dict[str, dict[str, float]] = field(default_factory=dict)

    def __call__(self, run: RunInfo) -> dict[str, float]:
        """Return a run's figures: calls, failures, errors, attempts, and items."""
        if run.run_key not in self.cache:
            tool = _run_tool_stats(self.ds, run.run_key)
            ledger = _ledger_counts(self.ds.ledger_by_run().get(run.run_key, []))
            self.cache[run.run_key] = tool | ledger
        return self.cache[run.run_key]

    def failure_rate(self, run: RunInfo) -> float | None:
        """Return failed over all tool calls, or None without calls."""
        data = self(run)
        return data["failures"] / data["calls"] if data["calls"] > 0 else None

    def error_count(self, run: RunInfo) -> float | None:
        """Return API errors plus StopFailures plus ledger errors."""
        data = self(run)
        return data["api_errors"] + data["stop_failures"] + data["errors"]

    def retry_amplification(self, run: RunInfo) -> float | None:
        """Return attempts per distinct work item, or None without items.

        The same figure as the run-efficiency API's ``retry_amplification``.
        """
        data = self(run)
        return data["attempts"] / data["items"] if data["items"] > 0 else None


def _retry_amplification(
    ds: Dataset, figures: RunFigures, amplification_max: float, flagged: set[str]
) -> list[Finding]:
    """Return DET-12 findings for runs whose attempts per item exceed the max."""
    findings: list[Finding] = []
    for run in ds.runs:
        if run.run_key in flagged:
            continue
        amplification = figures.retry_amplification(run)
        if amplification is not None and amplification > amplification_max:
            data = figures(run)
            start = run_start(ds, run) or ds.now
            findings.append(
                Finding(
                    rule_id="DET-12",
                    key=run.run_key,
                    message=f"retry amplification {amplification:.2f}",
                    severity="medium",
                    first_seen=start,
                    last_seen=run.last_event_at or ds.now,
                    tables=["ledger_events", "runs_index"],
                    params={
                        "retry_amplification": round(amplification, 3),
                        "attempts": int(data["attempts"]),
                        "items": int(data["items"]),
                    },
                    scope=run_scope(run),
                )
            )
    return findings


def det12_error_surge(ds: Dataset, params: Mapping[str, Any]) -> list[Finding]:
    """Failure rate and error counts above baseline; retry amplification above 1.5."""
    rate_floor = number(params, "sigma_floor_rate", 0.05)
    count_floor = number(params, "sigma_floor_count", 0.75)
    cold_rate = number(params, "cold_start_failure_rate", 0.5)
    cold_calls = number(params, "cold_start_min_calls", 6.0)
    cold_errors = number(params, "cold_start_error_count", 10.0)
    amplification_max = number(params, "retry_amplification_max", 1.5)
    figures = RunFigures(ds)

    def cold(name: str, value: float, run: RunInfo) -> bool:
        if name == "failure_rate":
            return value > cold_rate and figures(run)["calls"] >= cold_calls
        return value >= cold_errors

    findings = _baseline_findings(
        ds,
        params,
        Baseline(
            rule_id="DET-12",
            metrics={
                "failure_rate": figures.failure_rate,
                "error_count": figures.error_count,
            },
            floors={
                "failure_rate": {"floor_abs": rate_floor},
                "error_count": {"floor_abs": count_floor},
            },
            cold_start=cold,
        ),
    )
    flagged = {f.run_key for f in findings}
    findings.extend(_retry_amplification(ds, figures, amplification_max, flagged))
    return findings


def _gaps(lines: Sequence[LedgerLine]) -> list[float]:
    """Return the inter-event gaps (seconds) of a ledger in stamp order."""
    stamps = sorted(line.ts_parsed for line in lines if line.ts_parsed is not None)
    return [(b - a).total_seconds() for a, b in zip(stamps, stamps[1:])]


def _open_gate(lines: Sequence[LedgerLine]) -> LedgerLine | None:
    """Return the oldest gate_requested the one pairing rule leaves open.

    Gates pair as ``crewdash.common.gates`` does (by ``detail.gate`` label,
    latest open first, in any step; unlabeled within the step), so a request
    resolved in a later step is closed.
    """
    ordered = sorted(
        (line for line in lines if line.event in gates.GATE_EVENTS),
        key=lambda line: (line.line_no, line.event_id),
    )
    waits = gates.pair_gates(
        gates.GateLine(
            event=line.event,
            step=line.step,
            label=gates.gate_label(line.detail),
            ts=line.ts_parsed,
            ref=line.event_id,
        )
        for line in ordered
    )
    pending = gates.open_requests(waits)
    if not pending:
        return None
    by_id = {line.event_id: line for line in ordered}
    return by_id[pending[0].ref]


def det13_stall(  # pylint: disable=too-many-locals
    ds: Dataset, params: Mapping[str, Any]
) -> list[Finding]:
    """A running run silent past 3x its workflow's p95 gap; a gate wait past its SLA."""
    multiplier = number(params, "gap_multiplier", 3.0)
    default = number(params, "default_stall_seconds", 900.0)
    floor = number(params, "min_stall_seconds", 300.0)
    min_gaps = int(number(params, "min_history_gaps", 20))
    sla = number(params, "gate_wait_sla_seconds", 14400.0)
    no_progress = number(params, "no_progress_seconds", 43200.0)
    findings: list[Finding] = []
    ledgers = ds.ledger_by_run()
    for run in ds.runs:
        if run.status != "running":
            continue
        lines = [
            line
            for line in ledgers.get(run.run_key, [])
            if line.ts_parsed is None or line.ts_parsed <= ds.now
        ]
        stamps = [line.ts_parsed for line in lines if line.ts_parsed is not None]
        if not stamps:
            continue
        last = max(stamps)
        gate = _open_gate(lines)
        if gate is not None and gate.ts_parsed is not None:
            waited = (ds.now - gate.ts_parsed).total_seconds()
            if waited > sla:
                findings.append(
                    Finding(
                        rule_id="DET-13",
                        key=f"{run.run_key}:gate:{gate.event_id}",
                        message=f"gate waiting {int(waited)} s, above its SLA",
                        severity="medium",
                        first_seen=gate.ts_parsed,
                        last_seen=ds.now,
                        event_ids=[gate.event_id],
                        tables=["ledger_events", "runs_index"],
                        params={"gate_wait_seconds": int(waited), "sla_seconds": sla},
                        scope=run_scope(run),
                    )
                )
            continue
        history: list[float] = []
        for other in ds.runs:
            if (other.project, other.workflow) == (run.project, run.workflow):
                history.extend(_gaps(ledgers.get(other.run_key, [])))
        threshold = (
            max(multiplier * stats.percentile(history, 95.0), floor)
            if len(history) >= min_gaps
            else default
        )
        silent = (ds.now - last).total_seconds()
        # One stall finding per run (the digest), updated while it lasts; a
        # run silent for half a day is worth a push of its own.
        if silent > threshold:
            findings.append(
                Finding(
                    rule_id="DET-13",
                    key=f"{run.run_key}:stall",
                    message=f"running run silent for {int(silent)} s",
                    severity="low",
                    first_seen=last,
                    last_seen=ds.now,
                    event_ids=[lines[-1].event_id] if lines else [],
                    tables=["ledger_events", "runs_index"],
                    params={
                        "silent_seconds": int(silent),
                        "threshold_seconds": round(threshold, 1),
                    },
                    scope=run_scope(run),
                )
            )
        if silent > no_progress:
            findings.append(
                Finding(
                    rule_id="DET-13",
                    key=f"{run.run_key}:no_progress",
                    message=(
                        f"running run with no ledger event for "
                        f"{int(silent // 3600)} h"
                    ),
                    severity="medium",
                    first_seen=last,
                    last_seen=ds.now,
                    event_ids=[lines[-1].event_id] if lines else [],
                    tables=["ledger_events", "runs_index"],
                    params={"silent_seconds": int(silent)},
                    scope=run_scope(run),
                )
            )
    return findings


def _step_durations(
    ds: Dataset, run: RunInfo
) -> dict[str, tuple[datetime, datetime, bool, str]]:
    """Return {step: (start, end or now, finished, evidence id)} from the ledger."""
    out: dict[str, tuple[datetime, datetime, bool, str]] = {}
    starts: dict[str, LedgerLine] = {}
    ends: dict[str, LedgerLine] = {}
    for line in ds.ledger_by_run().get(run.run_key, []):
        if line.step == "run" or line.ts_parsed is None or line.ts_parsed > ds.now:
            continue
        if line.event == "step_start" and line.step not in starts:
            starts[line.step] = line
        elif line.event == "step_end":
            ends[line.step] = line
    for step, begin in starts.items():
        began = begin.ts_parsed
        if began is None:
            continue
        end = ends.get(step)
        if end is not None and end.ts_parsed is not None and end.ts_parsed >= began:
            out[step] = (began, end.ts_parsed, True, end.event_id)
        elif run.status == "running":
            out[step] = (began, ds.now, False, begin.event_id)
    return out


def _agent_durations(
    events: Sequence[HookEvent],
) -> list[tuple[str, str, datetime, datetime, str]]:
    """Return (agent_id, agent_type, start, end, evidence id) of finished sub-agents."""
    starts: dict[str, HookEvent] = {}
    out: list[tuple[str, str, datetime, datetime, str]] = []
    for event in events:
        if event.hook_event_name == "SubagentStart" and event.agent_id:
            starts.setdefault(event.agent_id, event)
        elif event.hook_event_name == "SubagentStop" and event.agent_id in starts:
            begin = starts.pop(event.agent_id)
            out.append(
                (
                    event.agent_id,
                    event.agent_type or begin.agent_type,
                    begin.ts,
                    event.ts,
                    event.event_id,
                )
            )
    return out


def det14_duration_outlier(  # pylint: disable=too-many-locals
    ds: Dataset, params: Mapping[str, Any]
) -> list[Finding]:
    """A step or sub-agent duration above 2x its own p95 history."""
    multiplier = number(params, "p95_multiplier", 2.0)
    min_runs = int(number(params, "cold_start_runs", 8))
    cold_max = number(params, "cold_start_max_step_seconds", 14400.0)
    cold_agent = number(params, "cold_start_max_agent_seconds", 7200.0)
    findings: list[Finding] = []
    for runs in runs_by_workflow(ds).values():
        history: dict[str, list[float]] = defaultdict(list)
        for _start, run in runs:
            durations = _step_durations(ds, run)
            for step, (begin, end, finished, evidence) in sorted(durations.items()):
                seconds = (end - begin).total_seconds()
                past = history[step]
                limit = (
                    multiplier * stats.percentile(past, 95.0)
                    if len(past) >= min_runs
                    else cold_max
                )
                if seconds > limit:
                    findings.append(
                        Finding(
                            rule_id="DET-14",
                            key=f"{run.run_key}:{step}",
                            message=(
                                f"{step} took {int(seconds)} s against a limit of "
                                f"{int(limit)} s"
                            ),
                            severity="low",
                            first_seen=begin,
                            last_seen=end,
                            event_ids=[evidence],
                            tables=["ledger_events"],
                            params={
                                "step": step,
                                "seconds": int(seconds),
                                "limit_seconds": int(limit),
                                "history_runs": len(past),
                            },
                            scope=run_scope(run),
                        )
                    )
                if finished:
                    past.append(seconds)
    agent_history: dict[tuple[tuple[str, str], str], list[float]] = defaultdict(list)
    sessions = sorted(
        ((ds.session_start(sid) or ds.now, sid) for sid in ds.hooks_by_session())
    )
    for _when, session_id in sessions:
        scope_key = ds.scope_key(session_id)
        for agent_id, agent_type, begin, end, evidence in _agent_durations(
            ds.hooks_by_session()[session_id]
        ):
            seconds = (end - begin).total_seconds()
            past = agent_history[(scope_key, agent_type)]
            limit = (
                multiplier * stats.percentile(past, 95.0)
                if len(past) >= min_runs
                else cold_agent
            )
            if seconds > limit:
                info = ds.session(session_id)
                findings.append(
                    Finding(
                        rule_id="DET-14",
                        key=f"{session_id}:{agent_id}",
                        message=(
                            f"sub-agent took {int(seconds)} s "
                            f"against {int(limit)} s"
                        ),
                        severity="low",
                        first_seen=begin,
                        last_seen=end,
                        session_id=session_id,
                        agent_id=agent_id,
                        event_ids=[evidence],
                        tables=["hook_events"],
                        params={"agent_type": agent_type, "seconds": int(seconds)},
                        scope=(
                            {
                                "project": info.project,
                                "workflow": info.workflow,
                                "run_id": info.run_id,
                                "run_key": info.run_key,
                            }
                            if info is not None
                            else None
                        ),
                    )
                )
            past.append(seconds)
    return findings


ToolMixes = dict[tuple[str, str], dict[str, float]]
"""Tool call counts per tool, per (project, workflow)."""


def _tool_mixes(ds: Dataset, weeks: int) -> tuple[date, ToolMixes, ToolMixes]:
    """Return (week start, this week's mixes, the trailing ``weeks`` weeks' mixes)."""
    today = ds.now.date()
    week_start = today - timedelta(days=6)
    base_start = week_start - timedelta(days=7 * weeks)
    current: ToolMixes = defaultdict(dict)
    base: ToolMixes = defaultdict(dict)
    for row in ds.tool_daily:
        if row.day > today or row.day < base_start:
            continue
        target = current if row.day >= week_start else base
        bucket = target[(row.project, row.workflow)]
        bucket[row.tool_name] = bucket.get(row.tool_name, 0.0) + row.tool_calls
    return week_start, current, base


def _drift_finding(
    ds: Dataset, group: tuple[str, str], week_start: date, weeks: int, divergence: float
) -> Finding:
    """Return the DET-23 finding of one workflow's diverged weekly tool mix."""
    when = datetime.combine(week_start, datetime.min.time(), tzinfo=ds.now.tzinfo)
    return Finding(
        rule_id="DET-23",
        key=f"{group[0]}:{group[1]}:{week_start.isoformat()}",
        message=f"tool mix diverged from the trailing {weeks} weeks "
        f"(JSD {divergence:.3f})",
        severity="info",
        first_seen=when,
        last_seen=ds.now,
        project=group[0],
        workflow=group[1],
        tables=["agg_tool_daily"],
        params={
            "jsd": round(divergence, 4),
            "week_start": week_start.isoformat(),
        },
    )


def det23_tool_mix_drift(ds: Dataset, params: Mapping[str, Any]) -> list[Finding]:
    """Jensen-Shannon divergence of this week's tool mix against the 4 weeks before."""
    weeks = int(number(params, "baseline_weeks", 4))
    threshold = number(params, "jsd_threshold", 0.1)
    min_baseline = number(params, "min_baseline_calls", 20.0)
    min_week = number(params, "min_week_calls", 10.0)
    week_start, current, base = _tool_mixes(ds, weeks)
    findings: list[Finding] = []
    for group, mix in sorted(current.items()):
        baseline_mix = base.get(group, {})
        if sum(mix.values()) < min_week or sum(baseline_mix.values()) < min_baseline:
            continue
        divergence = stats.jensen_shannon(mix, baseline_mix)
        if divergence <= threshold:
            continue
        findings.append(_drift_finding(ds, group, week_start, weeks, divergence))
    return findings
