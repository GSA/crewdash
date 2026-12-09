"""Workflow page: one workflow's runs and its trends across runs.

``/workflow`` lists every workflow; ``/workflow?workflow=<workflow_key>`` shows
one, with a live status strip, its recent runs (each row opens its Run page),
and trend charts (duration, tokens, cost) with table twins.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Final

import streamlit as st

from crewdash.ui.backend import Backend
from crewdash.ui.charts import line_spec
from crewdash.ui.lists import run_table, workflow_table
from crewdash.ui.nav import link, param
from crewdash.ui.text import (
    as_number,
    fmt_cost,
    fmt_duration,
    fmt_group,
    fmt_time,
    fmt_time_short,
    md_escape,
    status_label,
)
from crewdash.ui.widgets import (
    LIVE_SECONDS,
    QueryFailed,
    breadcrumb,
    chart_card,
    definitions_popover,
    fetch,
    heading,
    metric,
    palette,
    require_backend,
    safe,
    status_tile,
    table,
)

if TYPE_CHECKING:
    from contracts.interfaces import TrendPoint, WorkflowDetail

ONE_RUN_NOTE: Final[str] = (
    "One run with a value so far; the trend chart starts with the second run."
)


def render() -> None:
    """Draw the Workflow page."""
    backend = require_backend()
    key = param("workflow")
    if key is None:
        st.title("Workflows")
        workflows = safe("The workflow list", backend.queries.workflows)
        if workflows is not None:
            workflow_table(workflows)
        return
    try:
        detail = fetch("The workflow", lambda: backend.queries.workflow(key))
    except QueryFailed:
        return
    if detail is None:
        st.title("Workflow")
        st.warning("No workflow has this key.")
        link("overview", "Back to the overview")
        return
    breadcrumb(("overview", "Overview", {}))
    st.title(_name(detail))
    category = detail["category"] or "no category"
    st.caption(md_escape(f"Workflow · {detail['project']} · {category}"))
    live_workflow(backend, key)
    run_table(detail["recent_runs"], "Recent runs")
    _trends(detail["trend"])


def _name(detail: WorkflowDetail) -> str:
    """Return a workflow's display name, escaped for Markdown."""
    return md_escape(detail["workflow_title"] or detail["workflow"])


@st.fragment(run_every=LIVE_SECONDS)
def live_workflow(backend: Backend, key: str) -> None:
    """Live strip: run counts and the latest run's status."""
    detail = safe("The workflow", lambda: backend.queries.workflow(key))
    if detail is None:
        return
    columns = st.columns(4)
    metric(columns[0], "Runs", fmt_group(detail["runs"]))
    metric(columns[1], "Running", fmt_group(detail["runs_running"]))
    status_tile(columns[2], "Last run", detail["last_run_status"])
    metric(columns[3], "Last started", fmt_time_short(detail["last_started"]))
    definitions_popover(["Runs", "Running", "Last run", "Last started"])
    if detail["last_run_key"]:
        link("run", "Open the latest run", run=detail["last_run_key"])


def _trend_chart(
    title: str,
    unit: str,
    trend: Sequence[TrendPoint],
    value: Callable[[TrendPoint], float | None],
    shown: Callable[[float | None], str],
) -> None:
    """One trend across runs, with its table twin."""
    points: list[tuple[object, float]] = []
    rows: list[dict[str, object]] = []
    for point in trend:
        number = value(point)
        rows.append(
            {
                "run": point["run_id"],
                "started": fmt_time(point["started"]),
                "status": status_label(point["status"]),
                "value": shown(number),
            }
        )
        if number is not None:
            points.append((point["started"], number))
    columns = [("run", "Run"), ("started", "Started"), ("status", "Status")]
    if len(points) < 2:
        # A trend needs two runs; one run is a figure, shown in the table.
        with st.container(border=True):
            heading(title)
            st.caption(ONE_RUN_NOTE)
            table(rows, [*columns, ("value", unit)])
        return
    spec = line_spec(
        points, unit=unit, palette=palette(), description=f"{title} across runs"
    )
    chart_card(
        title,
        spec,
        rows,
        [*columns, ("value", unit)],
        caption="One point per run, by its start time (UTC).",
    )


def _trends(trend: Sequence[TrendPoint]) -> None:
    """Duration, tokens, and cost across runs."""
    if not trend:
        return
    left, middle, right = st.columns(3)
    with left:
        _trend_chart(
            "Run duration",
            "seconds",
            trend,
            lambda p: as_number(p["duration_seconds"]),
            fmt_duration,
        )
    with middle:
        _trend_chart(
            "Tokens per run",
            "tokens",
            trend,
            lambda p: float(p["input_tokens"] + p["output_tokens"]),
            fmt_group,
        )
    with right:
        _trend_chart(
            "Cost per run", "USD", trend, lambda p: as_number(p["cost_usd"]), fmt_cost
        )
