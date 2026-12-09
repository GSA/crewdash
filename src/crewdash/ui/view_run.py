"""Run page: the template's run panels, the two Mermaid graphs, and efficiency.

``/run`` lists recent runs; ``/run?run=<run_key>`` shows one run:

* the run's name once, with its id, project, and workflow in a caption;
* a live status strip re-queried every two seconds (the status as a badge);
* every dashboard-template panel drawn from the run's run.json-compatible
  document (``crewdash.ui.run_panels``), the long ones folded into
  expanders;
* the declared and observed Mermaid graphs side by side, each with its table
  twin and ``.mmd`` download;
* the efficiency panel: critical path, active, gate-wait, and unattributed
  time, retry amplification, and fan-out against the cap;
* the observed steps and the attributed sessions; each row opens its Step or
  Session page.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

import streamlit as st

from crewdash.common.columns import STEP_TABLE_LABELS
from crewdash.ui import run_panels
from crewdash.ui.backend import Backend
from crewdash.ui.charts import Bar, bar_spec
from crewdash.ui.lists import run_table, session_table
from crewdash.ui.nav import link, page_url, param
from crewdash.ui.text import (
    DASH,
    as_number,
    fmt_duration,
    fmt_group,
    fmt_of,
    fmt_ratio,
    fmt_share,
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
    show_graph,
    status_tile,
    table,
)

if TYPE_CHECKING:
    from contracts.interfaces import Efficiency, RunSummary, StepRow

STRIP_COLUMNS: Final[int] = 4
"""Tiles per row of the live strip: wide enough that no time is cut short."""


def render() -> None:
    """Draw the Run page."""
    backend = require_backend()
    key = param("run")
    if key is None:
        st.title("Runs")
        runs = safe("The run list", lambda: backend.queries.runs(limit=100))
        if runs is not None:
            run_table(runs, "Recent runs")
        return
    try:
        run = fetch("The run", lambda: backend.queries.run(key))
    except QueryFailed:
        return
    if run is None:
        st.title("Run")
        st.warning("No run has this key.")
        link("overview", "Back to the overview")
        return
    breadcrumb(
        ("overview", "Overview", {}),
        (
            "workflow",
            run["workflow_title"] or run["workflow"],
            {"workflow": run["workflow_key"]},
        ),
    )
    st.title(md_escape(run["workflow_title"] or run["workflow"]))
    st.caption(md_escape(run_caption(run)))
    live_run(backend, key)
    try:
        document = fetch("The run record", lambda: backend.queries.run_document(key))
    except QueryFailed:
        document = None
    if document:
        run_panels.render(document, key=key, now=datetime.now(UTC))
    else:
        st.info(
            "This run has no run record yet; the panels below come from the ledger."
        )
    steps = safe("The steps", lambda: backend.queries.steps(key)) or []
    _graphs(backend, run, steps, key)
    _efficiency(backend, key)
    step_table(steps, key)
    _sessions(backend, key)


def run_caption(run: RunSummary) -> str:
    """Return the line under the title: run id, project, and workflow slug."""
    return f"Run {run['run_id']} · {run['project']} · {run['workflow']}"


@st.fragment(run_every=LIVE_SECONDS)
def live_run(backend: Backend, key: str) -> None:
    """Live strip: status, steps, events, errors, retries, last event."""
    run = safe("The run status", lambda: backend.queries.run(key))
    if run is None:
        return
    values = [
        ("Steps done / total", fmt_of(run["steps_done"], run["steps_total"])),
        ("Events", fmt_group(run["events_total"])),
        ("Errors", fmt_group(run["errors"])),
        ("Retries", fmt_group(run["retries"])),
        ("Last event", fmt_time_short(run["last_event_at"])),
    ]
    columns = st.columns(STRIP_COLUMNS)
    status_tile(columns[0], "Status", run["status"])
    for index, (label, value) in enumerate(values, start=1):
        metric(columns[index % STRIP_COLUMNS], label, value)
    definitions_popover(["Status", *(label for label, _value in values)])
    if run["events_invalid"]:
        st.caption(
            f"{fmt_group(run['events_invalid'])} ledger lines failed validation."
        )


def _graphs(
    backend: Backend, run: RunSummary, steps: Sequence[StepRow], key: str
) -> None:
    """Declared and observed graphs, side by side."""
    graphs = backend.graphs
    declared, observed = st.columns(2)
    with declared:
        show_graph(
            "The declared graph",
            lambda: graphs.declared_graph(run, steps),
            graphs,
            f"declared-{key}",
        )
    with observed:
        show_graph(
            "The observed graph",
            lambda: graphs.observed_graph(run, steps),
            graphs,
            f"observed-{key}",
        )


def efficiency_tiles(eff: Efficiency) -> list[tuple[str, str]]:
    """Return the efficiency tiles (label, value)."""
    fan_out = fmt_of(eff["fan_out_peak"], eff["agents_cap"])
    cap = as_number(eff["agents_cap"])
    if cap is not None and eff["fan_out_peak"] > cap:
        fan_out += " ▲ over cap"
    return [
        ("Wall time", fmt_duration(eff["wall_seconds"])),
        ("Critical path", fmt_duration(eff["critical_path_seconds"])),
        ("Critical path share", fmt_share(eff["critical_path_share"])),
        ("Active time", fmt_duration(eff["active_seconds"])),
        ("Gate wait", fmt_duration(eff["gate_wait_seconds"])),
        ("Unattributed time", fmt_duration(eff["unattributed_seconds"])),
        ("Retry amplification", fmt_ratio(eff["retry_amplification"])),
        ("Agents launched / cap", fmt_of(eff["agents_launched"], eff["agents_cap"])),
        ("Fan-out peak / cap", fan_out),
    ]


def _efficiency(backend: Backend, key: str) -> None:
    """Efficiency figures and the time split, with its table twin."""
    eff = safe("The efficiency figures", lambda: backend.queries.efficiency(key))
    if eff is None:
        return
    with st.container(border=True):
        heading(
            "Efficiency",
            tip="How the run's wall time was spent and how much work ran in parallel.",
        )
        st.caption(f"Computed {fmt_time(eff['computed_at'])}")
        tiles = efficiency_tiles(eff)
        columns = st.columns(3)
        for index, (label, value) in enumerate(tiles):
            metric(columns[index % 3], label, value)
        path = " → ".join(eff["critical_path_steps"]) or DASH
        st.markdown(f"**Critical path:** {md_escape(path)}")
        definitions_popover([label for label, _value in tiles])
    split = [
        Bar("Active", float(eff["active_seconds"])),
        Bar("Gate wait", float(eff["gate_wait_seconds"])),
        Bar("Unattributed", float(eff["unattributed_seconds"])),
    ]
    spec = bar_spec(
        split,
        scale="nominal",
        unit="seconds",
        palette=palette(),
        description="Time split of the run: active, gate wait, unattributed",
    )
    chart_card(
        "Time split",
        spec,
        [{"part": part.label, "time": fmt_duration(part.value)} for part in split],
        [("part", "Part"), ("time", "Time")],
    )


def step_table(steps: Sequence[StepRow], key: str) -> None:
    """Declared and observed steps from the ledger; each row opens its Step page."""
    with st.container(border=True):
        heading(
            "Steps from the ledger",
            tip="Each step the record declares or the ledger saw; rows open steps.",
        )
        if not steps:
            st.caption("No step has been logged for this run.")
            return
        table(
            [
                {
                    "step": row["step_id"],
                    "name": row["name"],
                    "status": status_label(row["status"]),
                    "declared": "declared" if row["declared"] else "not declared",
                    "started": fmt_time(row["started"]),
                    "duration": fmt_duration(row["duration_seconds"]),
                    "retries": row["retries"],
                    "agents": fmt_of(row["agents_launched"], row["agents_cap"]),
                    "gates": row["gates_requested"],
                    "gate_wait": fmt_duration(row["gate_wait_seconds"]),
                    "errors": row["errors"],
                }
                for row in steps
            ],
            [
                *STEP_TABLE_LABELS,
                ("started", "Started"),
                ("duration", "Duration"),
                ("retries", "Retries"),
                ("agents", "Agents launched / cap"),
                ("gates", "Gates"),
                ("gate_wait", "Gate wait"),
                ("errors", "Errors"),
            ],
            urls=[page_url("step", run=key, step=row["step_id"]) for row in steps],
        )


def _sessions(backend: Backend, key: str) -> None:
    """Sessions attributed to the run; each row opens its Session page."""
    sessions = safe("The run's sessions", lambda: backend.queries.run_sessions(key))
    if sessions is not None:
        session_table(
            sessions, "Sessions", "No Claude Code session is attributed to this run."
        )
