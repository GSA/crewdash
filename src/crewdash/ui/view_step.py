"""Step page: a step's agent and tool timeline.

``/step?run=<run_key>&step=<step_id>`` shows a live status strip for the step,
its agent and tool timeline as a chart with a table twin, and the sessions
that did the work, each row opening its Session page.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

import streamlit as st

from crewdash.ui.backend import Backend
from crewdash.ui.charts import Span, span_rows, timeline_spec
from crewdash.ui.nav import link, page_url, param
from crewdash.ui.text import (
    fmt_duration,
    fmt_group,
    fmt_of,
    fmt_time,
    fmt_time_short,
    md_escape,
    parse_ts,
    short_id,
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
    status_badge,
    table,
)

if TYPE_CHECKING:
    from contracts.interfaces import StepRow, TimelineItem

STRIP_COLUMNS: Final[int] = 3
"""Tiles per row of the live strip: wide enough that no time is cut short."""


def render() -> None:
    """Draw the Step page."""
    backend = require_backend()
    run_key = param("run")
    step_id = param("step")
    if run_key is None or step_id is None:
        st.title("Step")
        st.info("Open a step from a run page.")
        link("run", "Recent runs")
        return
    try:
        run = fetch("The run", lambda: backend.queries.run(run_key))
        timeline = fetch(
            "The step timeline",
            lambda: backend.queries.step_timeline(run_key, step_id),
        )
    except QueryFailed:
        return
    crumbs: list[tuple[str, object, dict[str, str | None]]] = [
        ("overview", "Overview", {})
    ]
    if run is not None:
        crumbs.append(
            (
                "workflow",
                run["workflow_title"] or run["workflow"],
                {"workflow": run["workflow_key"]},
            )
        )
        crumbs.append(("run", f"Run {run['run_id']}", {"run": run_key}))
    breadcrumb(*crumbs)
    st.title(md_escape(step_id))
    live_step(backend, run_key, step_id)
    if timeline is None or not timeline["items"]:
        st.info("No agent or tool activity is recorded for this step.")
        return
    timeline_card(timeline["items"])
    _sessions(timeline["items"])


def find_step(steps: Sequence[StepRow], step_id: str) -> StepRow | None:
    """Return the step row with ``step_id``, or None."""
    for row in steps:
        if row["step_id"] == step_id:
            return row
    return None


def duration_text(row: StepRow, now: datetime) -> str:
    """Return a step's duration; a step still running shows its time so far."""
    if row["duration_seconds"] is None and row["status"] == "running":
        started = parse_ts(row["started"])
        if started is not None:
            return f"{fmt_duration((now - started).total_seconds())} so far"
    return fmt_duration(row["duration_seconds"])


@st.fragment(run_every=LIVE_SECONDS)
def live_step(backend: Backend, run_key: str, step_id: str) -> None:
    """Live strip: the step's name and status, timing, agents, retries, gates."""
    try:
        steps = fetch("The steps", lambda: backend.queries.steps(run_key))
    except QueryFailed:
        return
    row = find_step(steps, step_id)
    if row is None:
        st.warning("This run has no step with this id.")
        return
    with st.container(horizontal=True, vertical_alignment="center"):
        st.markdown(f"**{md_escape(row['name'])}**")
        status_badge(row["status"])
    values = [
        ("Started", fmt_time_short(row["started"])),
        ("Duration", duration_text(row, datetime.now(UTC))),
        ("Agents launched / cap", fmt_of(row["agents_launched"], row["agents_cap"])),
        ("Retries", fmt_group(row["retries"])),
        ("Gates", fmt_group(row["gates_requested"])),
        ("Gate wait", fmt_duration(row["gate_wait_seconds"])),
    ]
    columns = st.columns(STRIP_COLUMNS)
    for index, (label, value) in enumerate(values):
        metric(columns[index % STRIP_COLUMNS], label, value)
    definitions_popover([label for label, _value in values])


def item_label(item: TimelineItem) -> str:
    """Return a timeline row label: kind, then the item's label."""
    return f"{item['kind']}: {item['label'] or item['tool_name'] or item['agent_id']}"


def timeline_card(items: Sequence[TimelineItem]) -> None:
    """The agent and tool timeline, with its table twin."""
    now = datetime.now(UTC)
    colours = palette()
    spans = [
        Span(
            label=item_label(item),
            start=item["started_at"],
            end=item["ended_at"],
            status=item["status"],
        )
        for item in items
    ]
    _rows, left_out = span_rows(spans, now, colours)
    rows = [
        {
            "kind": item["kind"],
            "label": item["label"],
            "agent": item["agent_id"],
            "tool": item["tool_name"],
            "session": short_id(item["session_id"]),
            "status": status_label(item["status"]),
            "started": fmt_time(item["started_at"]),
            "ended": fmt_time(item["ended_at"]),
            "duration": fmt_duration(item["duration_seconds"]),
        }
        for item in items
    ]
    title = "Agent and tool timeline"
    chart_card(
        title,
        timeline_spec(spans, now=now, palette=colours, description=title),
        rows,
        [
            ("kind", "Kind"),
            ("label", "Item"),
            ("agent", "Agent"),
            ("tool", "Tool"),
            ("session", "Session"),
            ("status", "Status"),
            ("started", "Started"),
            ("ended", "Ended"),
            ("duration", "Duration"),
        ],
        caption=(
            "Bar length is elapsed time; colour and glyph are status. Short bars "
            "keep their status in the tooltip and the Table tab."
        ),
        note=(
            f"{left_out} items have no recorded start and are listed in the Table tab."
            if left_out
            else None
        ),
    )


def _sessions(items: Sequence[TimelineItem]) -> None:
    """The sessions that did the step's work; each row opens its Session page."""
    counts: dict[str, int] = {}
    for item in items:
        if item["session_id"]:
            counts[item["session_id"]] = counts.get(item["session_id"], 0) + 1
    if not counts:
        return
    with st.container(border=True):
        heading("Sessions", tip="Sessions with activity in this step.")
        table(
            [
                {"session": short_id(session_id), "items": count}
                for session_id, count in counts.items()
            ],
            [("session", "Session"), ("items", "Items")],
            urls=[page_url("session", session=session_id) for session_id in counts],
        )
