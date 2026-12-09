"""Overview page: what is running now, today's totals, cross-workflow statistics.

The whole page is one fragment re-run every two seconds: workflows and
runs running, sessions and agents active, today's totals, the running runs and
active sessions with drill-down links, the statistics of the last 30 days, and
every workflow seen.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Final

import streamlit as st

from crewdash.ui.backend import Backend
from crewdash.ui.charts import Bar, bar_spec
from crewdash.ui.lists import run_urls, session_urls, workflow_table
from crewdash.ui.text import (
    fmt_compact,
    fmt_cost,
    fmt_duration,
    fmt_group,
    fmt_of,
    fmt_time,
    md_escape,
    short_id,
    status_label,
)
from crewdash.ui.widgets import (
    LIVE_SECONDS,
    chart_card,
    definitions_popover,
    heading,
    metric,
    palette,
    require_backend,
    safe,
    table,
)

if TYPE_CHECKING:
    from contracts.interfaces import (
        GroupTotals,
        RunSummary,
        SessionSummary,
        Stats,
        Totals,
    )

UNATTRIBUTED_GROUP: Final[str] = "(unattributed)"
"""Name shown for the statistics group with no workflow, model, or agent kind."""
NO_KIND_GROUP: Final[str] = "(kind not reported)"
"""Name shown for OTel usage whose records carry no agent kind."""
STATS_SECONDS: Final[int] = 30
"""Refresh interval of the statistics card and the workflow list (the rollups
behind them refresh every 30 s)."""
STAT_COLUMNS: Final[int] = 4
"""Tiles per row on the statistics card (12 tiles in three rows), wide enough
that no label or duration is cut short."""


def render() -> None:
    """Draw the Overview page."""
    st.title("Overview")
    backend = require_backend()
    live_overview(backend)


def workflows_running(runs: Sequence[RunSummary]) -> int:
    """Return the number of distinct workflows with a running run."""
    return len({run["workflow_key"] for run in runs})


def tokens(totals: Totals) -> int:
    """Return input plus output tokens."""
    return int(totals["input_tokens"]) + int(totals["output_tokens"])


@st.fragment(run_every=LIVE_SECONDS)
def live_overview(backend: Backend) -> None:
    """The live part of the page, re-queried every two seconds."""
    overview = safe("The overview", backend.queries.overview)
    if overview is not None:
        st.caption(
            md_escape(
                f"As of {fmt_time(overview['generated_at'])}; refreshes every "
                f"{LIVE_SECONDS} s."
            )
        )
        running = overview["running_runs"]
        values = [
            ("Workflows running", fmt_group(workflows_running(running))),
            ("Runs running", fmt_group(len(running))),
            ("Sessions active", fmt_group(overview["active_session_count"])),
            ("Agents active", fmt_group(overview["active_agent_count"])),
        ]
        for column, (label, value) in zip(st.columns(4), values, strict=True):
            metric(column, label, value)
        definitions_popover([label for label, _value in values])
        _today(overview["today"])
        _running_runs(running)
        _active_sessions(overview["active_sessions"])
    live_statistics(backend)


@st.fragment(run_every=STATS_SECONDS)
def live_statistics(backend: Backend) -> None:
    """The statistics and the workflow list, re-queried every 30 seconds.

    They sum rollups that refresh every 30 s, so a two-second cadence only
    repeated seven queries and two charts per tab for the same figures.
    """
    stats = safe("The statistics", backend.queries.stats)
    if stats is not None:
        _stats(stats)
    workflows = safe("The workflow list", backend.queries.workflows)
    if workflows is not None:
        workflow_table(workflows)


def _today(today: Totals) -> None:
    """Today's totals (UTC day)."""
    with st.container(border=True):
        heading("Today (UTC)", tip="Totals of the current UTC day, from the rollups.")
        values = [
            ("Runs started today", fmt_group(today["runs_started"])),
            ("Steps done today", fmt_group(today["steps_done"])),
            ("Agents launched today", fmt_group(today["agents_launched"])),
            ("Tool calls today", fmt_group(today["tool_calls"])),
            ("Errors today", fmt_group(today["errors"])),
            ("Retries today", fmt_group(today["retries"])),
            ("Tokens today", fmt_compact(tokens(today))),
            ("Cost today", fmt_cost(today["cost_usd"])),
        ]
        columns = st.columns(4)
        for index, (label, value) in enumerate(values):
            metric(columns[index % 4], label, value)
        definitions_popover([label for label, _value in values])


def _running_runs(runs: Sequence[RunSummary]) -> None:
    """Runs in progress; each row opens its Run page."""
    with st.container(border=True):
        heading("Running now", tip="Runs in progress; each row opens its run.")
        if not runs:
            st.caption("No run is in progress.")
            return
        table(
            [
                {
                    "workflow": run["workflow_title"] or run["workflow"],
                    "project": run["project"],
                    "run": run["run_id"],
                    "status": status_label(run["status"]),
                    "steps": fmt_of(run["steps_done"], run["steps_total"]),
                    "agents": fmt_of(run["agents_launched"], run["agents_cap"]),
                    "started": fmt_time(run["started"]),
                    "last": fmt_time(run["last_event_at"]),
                }
                for run in runs
            ],
            [
                ("workflow", "Workflow"),
                ("project", "Project"),
                ("run", "Run"),
                ("status", "Status"),
                ("steps", "Steps done / total"),
                ("agents", "Agents launched / cap"),
                ("started", "Started"),
                ("last", "Last event"),
            ],
            urls=run_urls(runs),
        )


def _active_sessions(sessions: Sequence[SessionSummary]) -> None:
    """Sessions active now; each row opens its Session page."""
    with st.container(border=True):
        heading(
            "Active sessions",
            tip="Sessions with a recent event; each row opens its session.",
        )
        if not sessions:
            st.caption("No session is active.")
            return
        table(
            [
                {
                    "session": short_id(session["session_id"]),
                    "project": session["project"],
                    "workflow": session["workflow"],
                    "run": session["run_id"],
                    "state": status_label(session["state"]),
                    "model": session["main_model"],
                    "agents": session["agents_open"],
                    "tools": session["tool_calls"],
                    "last": fmt_time(session["last_event_at"]),
                }
                for session in sessions
            ],
            [
                ("session", "Session"),
                ("project", "Project"),
                ("workflow", "Workflow"),
                ("run", "Run"),
                ("state", "State"),
                ("model", "Main model"),
                ("agents", "Agents open"),
                ("tools", "Tool calls"),
                ("last", "Last event"),
            ],
            urls=session_urls(sessions),
        )


def group_name(group: GroupTotals) -> str:
    """Return a group's name; the store's empty group is the unattributed one."""
    return group["group"] or UNATTRIBUTED_GROUP


def kind_name(group: GroupTotals) -> str:
    """Return an agent-kind group's name; the rollup's ``none`` kind is spelled out.

    The rollup labels an OTel record ``none`` when it carries no
    ``query_source`` (a Claude Code version that does not send it).
    """
    return NO_KIND_GROUP if group["group"] == "none" else group_name(group)


def _group_rows(
    groups: Sequence[GroupTotals], name: Callable[[GroupTotals], str] = group_name
) -> list[dict[str, object]]:
    """Return table rows of grouped totals, named by ``name``."""
    return [
        {
            "group": name(group),
            "input": group["input_tokens"],
            "output": group["output_tokens"],
            "cache_read": group["cache_read_tokens"],
            "cache_creation": group["cache_creation_tokens"],
            "cost": fmt_cost(group["cost_usd"]),
            "tool_calls": group["tool_calls"],
            "errors": group["errors"],
        }
        for group in groups
    ]


GROUP_COLUMNS = [
    ("group", "Group"),
    ("input", "Input tokens"),
    ("output", "Output tokens"),
    ("cache_read", "Cache read tokens"),
    ("cache_creation", "Cache creation tokens"),
    ("cost", "Cost"),
    ("tool_calls", "Tool calls"),
    ("errors", "Errors"),
]


def _token_chart(
    title: str,
    groups: Sequence[GroupTotals],
    name: Callable[[GroupTotals], str] = group_name,
) -> None:
    """Tokens (input plus output) per group, with its table twin."""
    bars = [Bar(label=name(group), value=float(tokens(group))) for group in groups]
    spec = bar_spec(
        bars,
        scale="nominal",
        unit="tokens",
        palette=palette(),
        description=f"{title}: input plus output tokens per group",
    )
    chart_card(title, spec, _group_rows(groups, name), GROUP_COLUMNS)


def _stats(stats: Stats) -> None:
    """Cross-workflow statistics over the window."""
    totals = stats["totals"]
    with st.container(border=True):
        heading(
            "Cross-workflow statistics",
            tip="Every workflow over the window shown, from the rollups and runs.",
        )
        st.caption(
            md_escape(f"{fmt_time(stats['since'])} to {fmt_time(stats['until'])}")
        )
        agents = fmt_of(totals["agents_launched"], stats["agents_cap_sum"])
        values = [
            ("Runs", fmt_group(totals["runs_started"])),
            ("Steps done", fmt_group(totals["steps_done"])),
            ("Agents launched / cap", agents),
            ("Tool calls", fmt_group(totals["tool_calls"])),
            ("Errors", fmt_group(totals["errors"])),
            ("Retries", fmt_group(totals["retries"])),
            ("Gate wait", fmt_duration(totals["gate_wait_seconds"])),
            ("Cost", fmt_cost(totals["cost_usd"])),
            ("Run p50", fmt_duration(stats["run_p50_seconds"])),
            ("Run p95", fmt_duration(stats["run_p95_seconds"])),
            ("Step p50", fmt_duration(stats["step_p50_seconds"])),
            ("Step p95", fmt_duration(stats["step_p95_seconds"])),
        ]
        columns = st.columns(STAT_COLUMNS)
        for index, (label, value) in enumerate(values):
            metric(columns[index % STAT_COLUMNS], label, value)
        definitions_popover([label for label, _value in values])
    left, right = st.columns(2)
    with left:
        _token_chart("Tokens by model", stats["by_model"])
    with right:
        _token_chart("Tokens by main or sub-agent", stats["by_agent_kind"], kind_name)
    with st.container(border=True):
        heading("By workflow", tip="Token and cost totals of the window per workflow.")
        table(_group_rows(stats["by_workflow"]), GROUP_COLUMNS)
