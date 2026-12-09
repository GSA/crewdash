"""The dashboard template's run panels, drawn from a run.json-compatible document.

Reproduces every panel of clubhouse/dashboard_template (``assets/dashboard.js``)
on the Run page: header and progress, stat tiles, all metrics,
breakdown bars coloured by ``scale``, line charts, the filter row, the step
timeline, the steps with batches and gates, artifacts, the step log, policy
checks, source logs, the search budget, and the run log. As in the template, a
section absent from the record draws nothing, run totals sit above the filter
row, and the filter scopes only the step views below it.

The document comes from the store and is untrusted: every field is type-checked
as it is read, labels are escaped before any Markdown, and table cells are
plain text. The pure helpers at the top carry the template's arithmetic and are
tested without Streamlit.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final

import streamlit as st

from crewdash.ui.charts import Bar, Span, bar_spec, line_spec, span_rows, timeline_spec
from crewdash.ui.definitions import define
from crewdash.ui.nav import STEP_PATTERN, link
from crewdash.ui.text import (
    DASH,
    MAX_PROSE_CHARS,
    as_number,
    flatten,
    fmt_compact,
    fmt_duration,
    fmt_group,
    fmt_time,
    md_escape,
    parse_ts,
    seconds_between,
    status_glyph,
    status_label,
    status_word,
)
from crewdash.ui.widgets import (
    chart_card,
    definitions_popover,
    heading,
    metric,
    palette,
    table,
)

Doc = Mapping[str, Any]
SCHEMA_MAJOR: Final[str] = "1"
STEP_STATUSES: Final[tuple[str, ...]] = (
    "done",
    "running",
    "blocked",
    "failed",
    "pending",
    "skipped",
)
TILE_METRICS: Final[int] = 4
"""How many of the record's metrics are shown as tiles (the rest in the table)."""
TILE_COLUMNS: Final[int] = 3
"""Tiles per row: wide enough that a gate count with its pending part fits."""
ALL: Final[str] = "All"
RECORD_METRIC_HELP: Final[str] = (
    "A metric the run record reports (its metrics list); the delta is the "
    "record's own change figure."
)
"""Help of a tile whose label comes from the run record, not the dashboard."""

# --------------------------------------------------------------------------
# Typed readers for the untrusted document
# --------------------------------------------------------------------------


def as_map(value: object) -> Mapping[str, Any]:
    """Return ``value`` when it is a mapping, else an empty one."""
    return value if isinstance(value, Mapping) else {}


def as_items(value: object) -> list[Mapping[str, Any]]:
    """Return the mappings in a list value (anything else is dropped)."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, Mapping)]


def as_text(value: object) -> str:
    """Return a scalar as one line of text; containers and None give ``""``."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    return flatten(value)


def as_prose(value: object) -> str:
    """Return a scalar as one line of text with the longer prose cap."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    return flatten(value, limit=MAX_PROSE_CHARS)


def as_texts(value: object) -> list[str]:
    """Return the scalar items of a list value as text."""
    if not isinstance(value, list):
        return []
    return [text for text in (as_text(item) for item in value) if text]


def run_of(doc: Doc) -> Mapping[str, Any]:
    """Return the document's ``run`` block."""
    return as_map(doc.get("run"))


def workflow_of(doc: Doc) -> Mapping[str, Any]:
    """Return the document's ``run.workflow`` block."""
    return as_map(run_of(doc).get("workflow"))


def steps_of(doc: Doc) -> list[Mapping[str, Any]]:
    """Return the document's steps."""
    return as_items(doc.get("steps"))


# --------------------------------------------------------------------------
# Template arithmetic (assets/dashboard.js)
# --------------------------------------------------------------------------


def progress(doc: Doc) -> tuple[int, int, int]:
    """Return (done, total, percent): done steps against ``steps_declared``.

    Falls back to the logged step count when ``steps_declared`` is absent.
    """
    steps = steps_of(doc)
    done = sum(1 for step in steps if step.get("status") == "done")
    declared = as_number(workflow_of(doc).get("steps_declared"))
    total = int(declared) if declared else len(steps)
    percent = math.floor(done / total * 100 + 0.5) if total else 0
    return done, total, percent


def gate_counts(doc: Doc) -> tuple[int, int, int]:
    """Return (approved, total, pending) gates, counted across every batch."""
    gates = [
        as_map(batch.get("gate"))
        for step in steps_of(doc)
        for batch in as_items(step.get("batches"))
        if isinstance(batch.get("gate"), Mapping)
    ]
    approved = sum(1 for gate in gates if gate.get("decision") == "approved")
    pending = sum(1 for gate in gates if gate.get("decision") == "pending")
    return approved, len(gates), pending


def attention(doc: Doc) -> int:
    """Return the number of blocked or failed steps."""
    return sum(
        1 for step in steps_of(doc) if step.get("status") in ("blocked", "failed")
    )


def elapsed(doc: Doc, now: datetime) -> float | None:
    """Return the run's elapsed seconds, up to ``now`` while it has not ended."""
    run = run_of(doc)
    started = parse_ts(run.get("started"))
    if started is None:
        return None
    ended = parse_ts(run.get("ended")) or now
    return (ended - started).total_seconds()


def metric_text(item: Mapping[str, Any]) -> str:
    """Return a metric's display value per its ``format``."""
    value = item.get("value")
    kind = item.get("format")
    if kind == "duration_seconds":
        return fmt_duration(value)
    if kind == "percent":
        return f"{fmt_group(value)}%"
    return fmt_compact(value)


def metric_delta(item: Mapping[str, Any]) -> str | None:
    """Return a metric's delta as signed text, or None when it has none."""
    delta = as_number(item.get("delta"))
    if delta is None:
        return None
    return ("+" if delta > 0 else "") + fmt_compact(delta)


def tile_values(doc: Doc, now: datetime) -> list[tuple[str, str, str | None]]:
    """Return the stat tiles (label, value, delta) in the template's order."""
    seconds = elapsed(doc, now)
    tiles: list[tuple[str, str, str | None]] = [
        ("Elapsed", DASH if seconds is None else fmt_duration(seconds), None)
    ]
    approved, total, pending = gate_counts(doc)
    if total:
        value = f"{approved} / {total}" + (f" ({pending} pending)" if pending else "")
        tiles.append(("Gates", value, None))
    if isinstance(doc.get("artifacts"), list):
        count = len(as_items(doc.get("artifacts")))
        tiles.append(("Artifacts", fmt_group(count), None))
    needs = attention(doc)
    if needs:
        tiles.append(("Needs attention", fmt_group(needs), None))
    for item in as_items(doc.get("metrics"))[:TILE_METRICS]:
        label = as_text(item.get("label")) or as_text(item.get("key"))
        tiles.append((label, metric_text(item), metric_delta(item)))
    return tiles


def step_label(step: Mapping[str, Any]) -> str:
    """Return "N. name" for a step (the number is omitted when absent)."""
    number = as_number(step.get("number"))
    name = as_text(step.get("name")) or as_text(step.get("id")) or "step"
    return f"{fmt_group(number)}. {name}" if number is not None else name


def step_name(doc: Doc, step_id: object) -> str:
    """Return the name of the step with ``step_id``, else the id itself."""
    for step in steps_of(doc):
        if step.get("id") == step_id:
            return as_text(step.get("name")) or as_text(step_id)
    return as_text(step_id)


def visible_steps(doc: Doc, status: str, query: str) -> list[Mapping[str, Any]]:
    """Return the steps the filter row keeps (status, then a text match)."""
    needle = query.strip().lower()
    shown: list[Mapping[str, Any]] = []
    for step in steps_of(doc):
        if status != ALL and step.get("status") != status:
            continue
        haystack = " ".join(
            as_text(step.get(field)).lower() for field in ("name", "summary", "id")
        )
        if needle and needle not in haystack:
            continue
        shown.append(step)
    return shown


def gate_status(decision: object) -> str:
    """Return the status a gate decision is shown with (template mapping)."""
    mapping = {"approved": "done", "rejected": "failed", "pending": "warn"}
    return mapping.get(str(decision), "skipped")


def check_status(result: object) -> str:
    """Return the status a policy-check result is shown with (template mapping)."""
    if result == "pass":
        return "done"
    return "blocked" if result == "blocked" else "warn"


def scale_of(breakdown: Mapping[str, Any]) -> str:
    """Return a breakdown's colour scale; an unknown value draws as nominal."""
    scale = breakdown.get("scale")
    return scale if scale in ("nominal", "ordinal", "status") else "nominal"


def batch_line(batch: Mapping[str, Any]) -> str:
    """Return "Batch 1 · 8 items — ● gate approved" for one batch."""
    index = as_text(batch.get("index")) or "?"
    size = as_number(batch.get("size"))
    line = f"Batch {index}" + (f" · {fmt_group(size)} items" if size else "")
    gate = batch.get("gate")
    if isinstance(gate, Mapping):
        decision = as_text(gate.get("decision")) or "pending"
        line += f" — {status_glyph(gate_status(decision))} gate {decision}"
    return line


def step_facts(step: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Return a step's detail pairs in the template's order."""
    facts: list[tuple[str, str]] = []
    pairs: list[tuple[str, str]] = [
        ("Summary", as_prose(step.get("summary"))),
        ("Blocked", as_prose(step.get("blocked_reason"))),
    ]
    started = parse_ts(step.get("started"))
    if started is not None:
        pairs.append(("Started", fmt_time(step.get("started"))))
        seconds = seconds_between(step.get("started"), step.get("ended"))
        if seconds is not None:
            pairs.append(("Duration", fmt_duration(seconds)))
    pairs.append(("Reads", ", ".join(as_texts(step.get("reads")))))
    pairs.append(("Produces", ", ".join(as_texts(step.get("produces")))))
    agents = as_map(step.get("agents"))
    launched = as_number(agents.get("launched"))
    if launched is not None:
        cap = as_number(agents.get("cap"))
        text = fmt_group(launched) + (f" of {fmt_group(cap)} permitted" if cap else "")
        model = as_text(agents.get("model"))
        pairs.append(("Sub-agents", text + (f" · {model}" if model else "")))
    retries = as_number(step.get("retries"))
    if retries:
        pairs.append(("Retries", fmt_group(retries)))
    facts.extend((key, value) for key, value in pairs if value)
    return facts


# --------------------------------------------------------------------------
# Panels
# --------------------------------------------------------------------------


def render(doc: Doc, *, key: str, now: datetime) -> None:
    """Draw every template panel of a run document, in the template's order.

    The page's title and live status strip sit above; the record's own
    header line, progress, and tiles come first, then the step views stay
    open while the metrics table, the breakdowns, the charts over time, and
    the checks, logs, and budget fold into expanders.
    """
    colours = palette()
    _header(doc)
    _summary(doc, now)
    with st.expander(f"All metrics ({fmt_group(len(as_items(doc.get('metrics'))))})"):
        _all_metrics(doc)
    with st.expander("Breakdowns"):
        _breakdowns(doc, colours, key)
    with st.expander("Charts over time"):
        _series(doc, colours)
    shown, query = _filters(doc, key)
    _timeline(shown, colours, now)
    _step_list(shown, key)
    _artifacts(doc, shown)
    _events(doc, shown, query)
    with st.expander("Checks, logs, and budget"):
        _checks(doc)
        _logs_and_budget(doc)
        _run_log(doc)


def _header(doc: Doc) -> None:
    """Header line: file, category, run id and number, updated; schema warning.

    The run's title and status are drawn once by the page above this line.
    """
    run = run_of(doc)
    workflow = workflow_of(doc)
    parts = [as_text(workflow.get("file")), as_text(workflow.get("category"))]
    run_part = f"run {as_text(run.get('run_id')) or DASH}"
    number = as_number(run.get("run_number"))
    if number:
        run_part += f" (#{fmt_group(number)})"
    parts.append(run_part)
    if parse_ts(doc.get("updated")) is not None:
        parts.append(f"updated {fmt_time(doc.get('updated'))}")
    st.caption(md_escape(" · ".join(part for part in parts if part)))
    major = as_text(doc.get("schema_version")).split(".", 1)[0]
    if major and major != SCHEMA_MAJOR:
        st.warning(
            f"This record is schema {md_escape(doc.get('schema_version'))}; the "
            f"dashboard understands {SCHEMA_MAJOR}.x. Some panels may be missing "
            "or wrong."
        )


def _summary(doc: Doc, now: datetime) -> None:
    """Progress hero with its meter, and the stat tiles."""
    done, total, percent = progress(doc)
    with st.container(border=True):
        st.progress(
            min(max(percent, 0), 100) / 100,
            text=f"{done} of {total} steps complete ({percent}%)",
        )
        tiles = tile_values(doc, now)
        columns = st.columns(TILE_COLUMNS)
        for index, (label, value, delta) in enumerate(tiles):
            metric(
                columns[index % TILE_COLUMNS],
                label,
                value,
                delta,
                tip=define(label) or RECORD_METRIC_HELP,
            )
        definitions_popover([label for label, _value, _delta in tiles])


def _all_metrics(doc: Doc) -> None:
    """Every metric, when there are more than the four shown as tiles."""
    items = as_items(doc.get("metrics"))
    if len(items) <= TILE_METRICS:
        return
    rows = [
        {
            "label": as_text(item.get("label")),
            "value": metric_text(item),
            "step": step_name(doc, item.get("step")) or DASH,
            "status": status_label(item.get("status")) if item.get("status") else "",
        }
        for item in items
    ]
    with st.container(border=True):
        heading("All metrics")
        table(
            rows,
            [
                ("label", "Metric"),
                ("value", "Value"),
                ("step", "Step"),
                ("status", "Status"),
            ],
        )


def _has_rows(breakdown: Mapping[str, Any]) -> bool:
    """Return True when any item of a breakdown has a non-zero value."""
    return any(as_number(i.get("value")) for i in as_items(breakdown.get("items")))


def _breakdowns(doc: Doc, colours: Mapping[str, str], key: str) -> None:
    """Breakdown bars, coloured by each breakdown's ``scale``.

    Breakdowns whose every value is zero are drawn only when asked for, so a
    young run's empty charts do not crowd out the ones with rows.
    """
    listed = [b for b in as_items(doc.get("breakdowns")) if as_items(b.get("items"))]
    if not listed:
        st.caption("The run record has no breakdowns.")
        return
    empty = [b for b in listed if not _has_rows(b)]
    breakdowns = [b for b in listed if _has_rows(b)]
    if empty:
        count = len(empty)
        shown = st.toggle(
            f"Show {count} breakdown{'' if count == 1 else 's'} with no rows",
            key=f"empty-breakdowns-{key}",
        )
        if shown:
            breakdowns = listed
    if not breakdowns:
        return
    columns = st.columns(2) if len(breakdowns) > 1 else [st.container()]
    for index, breakdown in enumerate(breakdowns):
        with columns[index % len(columns)]:
            _breakdown_card(breakdown, colours)


def _breakdown_card(breakdown: Mapping[str, Any], colours: Mapping[str, str]) -> None:
    """One breakdown as a bar chart card with its table twin."""
    scale = scale_of(breakdown)
    unit = as_text(breakdown.get("unit"))
    label = as_text(breakdown.get("label")) or as_text(breakdown.get("key"))
    bars = [
        Bar(
            label=as_text(item.get("label")),
            value=as_number(item.get("value")) or 0.0,
            status=as_text(item.get("status")) or None,
        )
        for item in as_items(breakdown.get("items"))
    ]
    rows = [
        {
            "label": item.label,
            "value": fmt_group(item.value),
            "status": status_label(item.status) if scale == "status" else None,
        }
        for item in bars
    ]
    table_columns = [("label", "Category"), ("value", unit or "Count")]
    if scale == "status":
        table_columns.append(("status", "Status"))
    spec = bar_spec(
        bars,
        scale=scale,
        unit=unit,
        palette=colours,
        description=f"{label}: bar chart on a {scale} scale",
    )
    chart_card(label, spec, rows, table_columns, caption=breakdown.get("note"))


def _series(doc: Doc, colours: Mapping[str, str]) -> None:
    """Line charts of the document's series."""
    series = [s for s in as_items(doc.get("series")) if as_items(s.get("points"))]
    if not series:
        return
    columns = st.columns(2)
    for index, item in enumerate(series):
        unit = as_text(item.get("unit"))
        label = as_text(item.get("label")) or as_text(item.get("key"))
        points: list[tuple[object, float]] = []
        for point in as_items(item.get("points")):
            y = as_number(point.get("y"))
            if y is not None:
                points.append((point.get("x"), y))
        rows = [
            {
                "x": fmt_time(x) if parse_ts(x) else as_text(x),
                "y": fmt_group(y),
            }
            for x, y in points
        ]
        spec = line_spec(
            points, unit=unit, palette=colours, description=f"{label}: line chart"
        )
        with columns[index % 2]:
            chart_card(label, spec, rows, [("x", "Point"), ("y", unit or "Value")])


def _filters(doc: Doc, key: str) -> tuple[list[Mapping[str, Any]], str]:
    """The filter row; returns the steps it keeps and the search text."""
    present = {as_text(step.get("status")) for step in steps_of(doc)}
    options = [ALL] + [status for status in STEP_STATUSES if status in present]
    with st.container(border=True):
        status_col, search_col, count_col = st.columns([1, 2, 1])
        status = status_col.selectbox(
            "Step status",
            options,
            key=f"run-{key}-status",
            format_func=lambda value: str(value).capitalize(),
        )
        query = search_col.text_input(
            "Filter steps and log",
            key=f"run-{key}-query",
            placeholder="Filter steps and log…",
        )
        shown = visible_steps(doc, str(status or ALL), str(query or ""))
        total = len(steps_of(doc))
        count = f"{total} steps"
        if len(shown) != total:
            count = f"{len(shown)} of {total} steps"
        count_col.caption(count)
    return shown, str(query or "")


def _timeline(
    shown: Sequence[Mapping[str, Any]], colours: Mapping[str, str], now: datetime
) -> None:
    """Step timeline: bar length is elapsed time; colour and glyph are status."""
    caption = "Bar length is elapsed time; colour and glyph are status."
    if not shown:
        with st.container(border=True):
            heading("Step timeline")
            st.caption("No steps match the current filter.")
        return
    spans = [
        Span(
            label=step_label(step),
            start=step.get("started"),
            end=step.get("ended"),
            status=as_text(step.get("status")),
        )
        for step in shown
    ]
    _rows, left_out = span_rows(spans, now, colours)
    rows = [
        {
            "name": step_label(step),
            "status": status_label(step.get("status")),
            "started": fmt_time(step.get("started")),
            "duration": fmt_duration(
                seconds_between(step.get("started"), step.get("ended"))
            ),
        }
        for step in shown
    ]
    note = (
        f"{left_out} of {len(shown)} steps have no recorded start; they are laid out "
        "in order in the Table tab."
        if left_out
        else None
    )
    spec = timeline_spec(spans, now=now, palette=colours, description="Step timeline")
    chart_card(
        "Step timeline",
        spec,
        rows,
        [
            ("name", "Step"),
            ("status", "Status"),
            ("started", "Started"),
            ("duration", "Duration"),
        ],
        caption=caption,
        note=note,
    )


def _step_list(shown: Sequence[Mapping[str, Any]], key: str) -> None:
    """Steps: each expands to inputs, outputs, sub-agents, batches, and gates."""
    with st.container(border=True):
        heading("Steps")
        st.caption("Select a step for its inputs, outputs, batches and gates.")
        if not shown:
            st.caption("No steps match the current filter.")
        for step in shown:
            label = f"{step_label(step)}  {status_label(step.get('status'))}"
            with st.expander(md_escape(label)):
                facts = step_facts(step)
                if facts:
                    st.markdown(
                        "  \n".join(
                            f"**{md_escape(name)}:** "
                            f"{md_escape(value, limit=MAX_PROSE_CHARS)}"
                            for name, value in facts
                        )
                    )
                batches = as_items(step.get("batches"))
                if batches:
                    st.markdown(
                        "**Batches:**  \n"
                        + "  \n".join(md_escape(batch_line(b)) for b in batches)
                    )
                step_id = as_text(step.get("id"))
                if STEP_PATTERN.match(step_id):
                    link(
                        "step",
                        "Open the step's agent and tool timeline",
                        run=key,
                        step=step_id,
                    )


def _artifacts(doc: Doc, shown: Sequence[Mapping[str, Any]]) -> None:
    """Artifacts written by the run, scoped to the steps in view."""
    artifacts = as_items(doc.get("artifacts"))
    if not artifacts:
        return
    ids = {as_text(step.get("id")) for step in shown}
    rows = [a for a in artifacts if not a.get("step") or as_text(a.get("step")) in ids]
    with st.container(border=True):
        heading("Artifacts")
        st.caption(
            f"{len(rows)} file{'' if len(rows) == 1 else 's'} written by this run"
        )
        if not rows:
            st.caption("No artifacts for the steps in view.")
            return
        table(
            [
                {
                    "path": as_text(a.get("path")),
                    "kind": as_text(a.get("kind")) or DASH,
                    "step": step_name(doc, a.get("step")) if a.get("step") else DASH,
                    "words": as_number(a.get("words")),
                    "updated": fmt_time(a.get("updated")),
                }
                for a in rows
            ],
            [
                ("path", "Path"),
                ("kind", "Kind"),
                ("step", "Step"),
                ("words", "Words"),
                ("updated", "Updated"),
            ],
        )


def _events(doc: Doc, shown: Sequence[Mapping[str, Any]], query: str) -> None:
    """Step log (events.jsonl), scoped by the filter row."""
    events = as_items(doc.get("events"))
    if not events:
        return
    ids = {as_text(step.get("id")) for step in shown}
    needle = query.strip().lower()
    rows = []
    for event in events:
        step = as_text(event.get("step"))
        if step and step != "run" and step not in ids:
            continue
        text = f"{as_text(event.get('message'))} {as_text(event.get('event'))}".lower()
        if needle and needle not in text:
            continue
        rows.append(
            {
                "time": fmt_time(event.get("ts")),
                "level": as_text(event.get("level")) or "info",
                "step": as_text(step) or DASH,
                "event": as_text(event.get("event")) or DASH,
                "message": flatten(event.get("message"), limit=MAX_PROSE_CHARS),
            }
        )
    with st.container(border=True):
        heading("Step log")
        st.caption("events.jsonl — newest last")
        if not rows:
            st.caption("No log entries match the current filter.")
            return
        table(
            rows,
            [
                ("time", "Time"),
                ("level", "Level"),
                ("step", "Step"),
                ("event", "Event"),
                ("message", "Message"),
            ],
        )


def _checks(doc: Doc) -> None:
    """Policy checks with their results (glyph and word)."""
    checks = as_items(doc.get("checks"))
    if not checks:
        return
    rows = [
        {
            "policy": as_text(check.get("policy")),
            "step": step_name(doc, check.get("step")) if check.get("step") else DASH,
            "result": f"{status_glyph(check_status(check.get('result')))} "
            f"{status_word(check.get('result'))}",
            "findings": " · ".join(as_texts(check.get("findings"))),
        }
        for check in checks
    ]
    with st.container(border=True):
        heading("Policy checks")
        st.caption("Results recorded under this repo's policies")
        table(
            rows,
            [
                ("policy", "Policy"),
                ("step", "Step"),
                ("result", "Result"),
                ("findings", "Findings"),
            ],
        )


def _logs_and_budget(doc: Doc) -> None:
    """Source logs and the search budget, side by side."""
    logs = as_items(doc.get("logs"))
    budget = as_map(doc.get("budget"))
    engines = as_items(budget.get("engines"))
    show_budget = bool(budget) and (
        budget.get("actual_calls") is not None or bool(engines)
    )
    if not logs and not show_budget:
        return
    left, right = st.columns(2)
    if logs:
        with left, st.container(border=True):
            heading("Source logs")
            st.caption("These hold the rows the totals above count.")
            table(
                [
                    {
                        "path": as_text(log.get("path")),
                        "kind": as_text(log.get("kind")) or DASH,
                        "rows": as_number(log.get("rows")),
                        "description": as_text(log.get("description")),
                    }
                    for log in logs
                ],
                [
                    ("path", "File"),
                    ("kind", "Kind"),
                    ("rows", "Rows"),
                    ("description", "Description"),
                ],
            )
    if show_budget:
        with right, st.container(border=True):
            _budget(budget, engines)


def _budget(budget: Mapping[str, Any], engines: Sequence[Mapping[str, Any]]) -> None:
    """Search budget: limit, calls per engine, and planned queries not run."""
    heading("Search budget")
    parts = []
    if as_number(budget.get("limit")):
        parts.append(f"Session limit {fmt_group(budget.get('limit'))}")
    if as_number(budget.get("actual_calls")) is not None:
        parts.append(f"{fmt_group(budget.get('actual_calls'))} calls made")
    if as_number(budget.get("estimated_calls")) is not None:
        parts.append(f"{fmt_group(budget.get('estimated_calls'))} estimated")
    if parts:
        st.caption(md_escape(" · ".join(parts)))
    if engines:
        table(
            [
                {
                    "engine": as_text(engine.get("engine")),
                    "counts": (
                        "no" if engine.get("counts_against_budget") is False else "yes"
                    ),
                    "calls": as_number(engine.get("calls")),
                }
                for engine in engines
            ],
            [
                ("engine", "Engine"),
                ("counts", "Counts against budget"),
                ("calls", "Calls"),
            ],
        )
    unrun = as_texts(budget.get("unrun_planned_queries"))
    if unrun:
        st.caption(f"Planned but not run: {len(unrun)}")
        st.markdown("\n".join(f"- {md_escape(query)}" for query in unrun))


def _run_log(doc: Doc) -> None:
    """Run log: what was added or changed, left untouched, and notes."""
    run = run_of(doc)
    pairs = [
        ("Added or changed", as_prose(run.get("added_or_changed"))),
        ("Deliberately untouched", as_prose(run.get("deliberately_untouched"))),
        ("Notes", as_prose(run.get("notes"))),
    ]
    present = [(name, value) for name, value in pairs if value]
    if not present:
        return
    with st.container(border=True):
        heading("Run log")
        st.markdown(
            "  \n".join(
                f"**{name}:** {md_escape(value, limit=MAX_PROSE_CHARS)}"
                for name, value in present
            )
        )
