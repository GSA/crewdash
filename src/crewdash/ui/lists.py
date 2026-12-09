"""Run, session, and workflow lists shared by several pages.

Each list is a table whose first column opens the row's detail page
(``/run?run=``, ``/session?session=``, ``/workflow?workflow=``) in a new tab;
every column carries its definition as help.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Final

import streamlit as st

from crewdash.ui.nav import page_url
from crewdash.ui.text import (
    fmt_cost,
    fmt_duration,
    fmt_of,
    fmt_time,
    short_id,
    status_label,
)
from crewdash.ui.widgets import Column, heading, table

if TYPE_CHECKING:
    from contracts.interfaces import RunSummary, SessionSummary, WorkflowSummary

RUN_COLUMNS: Final[list[Column]] = [
    ("run", "Run"),
    ("status", "Status"),
    ("started", "Started"),
    ("duration", "Duration"),
    ("steps", "Steps done / total"),
    ("agents", "Agents launched / cap"),
    ("retries", "Retries"),
    ("errors", "Errors"),
    ("cost", "Cost"),
]
SESSION_COLUMNS: Final[list[Column]] = [
    ("session", "Session"),
    ("state", "State"),
    ("attribution", "Attribution"),
    ("model", "Main model"),
    ("agents", "Agents launched"),
    ("tools", "Tool calls"),
    ("cost", "Cost"),
    ("last", "Last event"),
]
WORKFLOW_COLUMNS: Final[list[Column]] = [
    ("workflow", "Workflow"),
    ("project", "Project"),
    ("category", "Category"),
    ("runs", "Runs"),
    ("running", "Running"),
    ("last", "Last run"),
    ("started", "Last started"),
]


def run_urls(runs: Sequence[RunSummary]) -> list[str | None]:
    """Return each run's Run page URL."""
    return [page_url("run", run=run["run_key"]) for run in runs]


def session_urls(sessions: Sequence[SessionSummary]) -> list[str | None]:
    """Return each session's Session page URL."""
    return [page_url("session", session=s["session_id"]) for s in sessions]


def workflow_urls(workflows: Sequence[WorkflowSummary]) -> list[str | None]:
    """Return each workflow's Workflow page URL."""
    return [page_url("workflow", workflow=w["workflow_key"]) for w in workflows]


def run_rows(runs: Sequence[RunSummary]) -> list[dict[str, object]]:
    """Return the table rows of a run list."""
    return [
        {
            "run": run["run_id"],
            "status": status_label(run["status"]),
            "started": fmt_time(run["started"]),
            "duration": fmt_duration(run["duration_seconds"]),
            "steps": fmt_of(run["steps_done"], run["steps_total"]),
            "agents": fmt_of(run["agents_launched"], run["agents_cap"]),
            "retries": run["retries"],
            "errors": run["errors"],
            "cost": fmt_cost(run["cost_usd"]),
        }
        for run in runs
    ]


def session_rows(sessions: Sequence[SessionSummary]) -> list[dict[str, object]]:
    """Return the table rows of a session list."""
    return [
        {
            "session": short_id(session["session_id"]),
            "state": status_label(session["state"]),
            "attribution": session["attribution"],
            "model": session["main_model"],
            "agents": session["agents_launched"],
            "tools": session["tool_calls"],
            "cost": fmt_cost(session["cost_usd"]),
            "last": fmt_time(session["last_event_at"]),
        }
        for session in sessions
    ]


def workflow_rows(workflows: Sequence[WorkflowSummary]) -> list[dict[str, object]]:
    """Return the table rows of a workflow list."""
    return [
        {
            "workflow": item["workflow_title"] or item["workflow"],
            "project": item["project"],
            "category": item["category"],
            "runs": item["runs"],
            "running": item["runs_running"],
            "last": status_label(item["last_run_status"]),
            "started": fmt_time(item["last_started"]),
        }
        for item in workflows
    ]


def run_table(runs: Sequence[RunSummary], title: str) -> None:
    """A run list card; each row opens its Run page."""
    with st.container(border=True):
        heading(title, tip="Each row opens its run; times are UTC.")
        if not runs:
            st.caption("No runs yet.")
            return
        table(run_rows(runs), RUN_COLUMNS, urls=run_urls(runs))


def session_table(sessions: Sequence[SessionSummary], title: str, empty: str) -> None:
    """A session list card; each row opens its Session page."""
    with st.container(border=True):
        heading(title, tip="Each row opens its session; times are UTC.")
        if not sessions:
            st.caption(empty)
            return
        table(session_rows(sessions), SESSION_COLUMNS, urls=session_urls(sessions))


def workflow_table(workflows: Sequence[WorkflowSummary]) -> None:
    """The workflow list card; each row opens its Workflow page."""
    with st.container(border=True):
        heading("Workflows", tip="Every workflow seen; each row opens its page.")
        if not workflows:
            st.caption("No workflow has been seen yet.")
            return
        table(workflow_rows(workflows), WORKFLOW_COLUMNS, urls=workflow_urls(workflows))
