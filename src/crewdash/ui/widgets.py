"""Shared Streamlit building blocks: palette, guarded queries, tables, charts, graphs.

* Every stat tile (``metric``), every table column (``table``), and every
  card heading that takes one carries the label's definition from
  ``crewdash.ui.definitions`` as its help text; ``definitions_popover`` lists
  a card's definitions for readers who do not hover.
* A table whose rows have a page gets an ``Open`` link column
  (``st.column_config.LinkColumn``) instead of a list of links below it.
* A status is shown as a badge (``status_tile``, ``status_badge``): its glyph
  and word, coloured by the status role, never colour alone.
* Every chart is drawn by ``chart_card`` with a table twin in a second tab, so
  no value is reachable only by hovering.
* Every graph is drawn by ``graph_panel`` with ``st.mermaid_chart(body, alt=...)``
  from the ``Graphs`` Protocol, its table twin, and a ``.mmd`` download.
  The UI never edits the Mermaid source; it refuses to draw a source that holds a
  backtick, an init directive, a click directive, or a script URL, and shows the
  table twin instead.
* Query failures (a store outage, for example) are shown as an error naming the
  panel and the exception type, logged with the traceback, and never raised to
  the page, so the rest of the page and the live panels keep working.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Final, Literal, TypeVar

import streamlit as st

from crewdash.ui.backend import Backend, BackendUnavailable, get_backend
from crewdash.ui.definitions import define
from crewdash.ui.nav import link
from crewdash.ui.text import MAX_PROSE_CHARS, flatten, md_escape, status_key
from crewdash.ui.text import status_label as status_text
from crewdash.ui.tokens import DEFAULT_ROLE, MODES, PALETTES, STATUS_ROLE

if TYPE_CHECKING:
    from contracts.interfaces import GraphModel, Graphs

LOG = logging.getLogger(__name__)
T = TypeVar("T")

LIVE_SECONDS: Final[int] = 2
"""Refresh interval of every live fragment (``@st.fragment(run_every=2)``)."""

THEME_KEY: Final[str] = "crewdash_theme"
"""Session-state key of a chart palette chosen instead of the app theme (tests)."""
OPEN_COLUMN: Final[str] = "Open"
"""Header of the link column that opens a table row's page."""
OPEN_TEXT: Final[str] = "Open ↗"
"""Text of every cell of the link column (the link opens in a new tab)."""
DEFINITIONS_LABEL: Final[str] = "Definitions"
MAX_ALT_CHARS: Final[int] = 1000
MAX_CELL_CHARS: Final[int] = 2000
MAX_MERMAID_CHARS: Final[int] = 50000
"""Mermaid's default ``maxTextSize``; the bundled setting is unverified."""

GRAPH_KINDS: Final[tuple[str, ...]] = (
    "declared",
    "observed",
    "session_tree",
    "services",
)
GRAPH_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"^g[0-9a-f]{16}$")
EXPECTED_PROBLEMS: Final[frozenset[str]] = frozenset(
    {"is empty", "is too large to draw", "could not be rendered"}
)
"""Reasons a graph is not drawn that are no fault of the data (shown as info)."""
_CLICK_LINE: Final[re.Pattern[str]] = re.compile(r"(?mi)^\s*click\b")

LEGENDS: Final[Mapping[str, str]] = {
    "declared": "Steps and sub-steps in the order the run declared them.",
    "observed": (
        "Each node shows its status as a glyph and a word, with durations, "
        "retries, and gate waits on the edges. Dashed: a step the run never "
        "declared."
    ),
    "session_tree": (
        "Solid edge: a lineage link from a trace, hook, or transcript. Dashed "
        "edge: a link inferred from timing. A sub-agent behind an 'unresolved' "
        "node is ambiguous: its spawning call is never guessed."
    ),
    "services": "Each service shows its health as a glyph and a word.",
}

Column = tuple[str, str]
"""A table column: (row key, header label)."""

BadgeColour = Literal["red", "orange", "yellow", "blue", "green", "violet", "gray"]
BADGE_COLOURS: Final[Mapping[str, BadgeColour]] = {
    "status-good": "green",
    "accent": "blue",
    "status-warning": "yellow",
    "status-serious": "orange",
    "status-critical": "red",
    "muted-mark": "gray",
}
"""``st.badge`` colour of each status colour role (the glyph and word carry it)."""


class QueryFailed(Exception):
    """Raised by ``fetch`` after it has shown a query failure on the page."""


def palette_mode() -> str:
    """Return ``light`` or ``dark``: the viewer's choice, else the app theme."""
    choice = st.session_state.get(THEME_KEY, "auto")
    if choice in MODES:
        return str(choice)
    theme = getattr(st.context, "theme", None)
    kind = theme.get("type") if isinstance(theme, Mapping) else None
    if kind is None and theme is not None:
        kind = getattr(theme, "type", None)
    return "dark" if kind == "dark" else "light"


def palette() -> Mapping[str, str]:
    """Return the template colour tokens for the current mode."""
    return PALETTES[palette_mode()]


def require_backend() -> Backend:
    """Return the backend, or show why the store cannot be read and stop the page."""
    try:
        return get_backend()
    except BackendUnavailable as exc:
        st.error(f"The dashboard cannot read the store: {md_escape(exc)}.")
        st.stop()


def fetch(label: str, call: Callable[[], T]) -> T:
    """Run one query; on failure show an error, log it, and raise ``QueryFailed``."""
    try:
        return call()
    except Exception as exc:  # pylint: disable=broad-exception-caught
        LOG.exception("query failed: %s", label)
        st.error(
            f"{md_escape(label)} could not be loaded ({type(exc).__name__}). "
            "The store may be unreachable; live panels retry on their next refresh."
        )
        raise QueryFailed(label) from exc


def safe(label: str, call: Callable[[], T]) -> T | None:
    """Run one query; on failure show the error and return None."""
    try:
        return fetch(label, call)
    except QueryFailed:
        return None


def heading(title: object, *, tip: str | None = None) -> None:
    """Draw a card heading from a (possibly data-derived) title.

    ``tip`` (a sentence on what the card shows) appears as a hover tip.
    """
    st.markdown(f"##### {md_escape(title)}", help=tip)


def definitions_popover(labels: Iterable[str]) -> None:
    """A "Definitions" popover listing the definition of each label that has one."""
    found = [(label, define(label)) for label in labels]
    lines = [f"- **{md_escape(label)}**: {text}" for label, text in found if text]
    if not lines:
        return
    with st.popover(DEFINITIONS_LABEL, icon=":material/info:"):
        st.markdown("\n".join(lines))


def status_badge(status: object, *, prefix: str = "") -> None:
    """Draw a status as a badge: its glyph and word, coloured by its role."""
    role = STATUS_ROLE.get(status_key(status), DEFAULT_ROLE)
    st.badge(f"{prefix}{status_text(status)}", color=BADGE_COLOURS.get(role, "gray"))


def status_tile(column: Any, label: str, status: object) -> None:
    """Draw a stat tile whose value is a status badge (never truncated)."""
    with column:
        st.caption(md_escape(label), help=define(label))
        status_badge(status)


def cell(value: object) -> str | int | float | None:
    """Return a value as a plain table cell (lists joined, mappings as JSON)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, (list, tuple)):
        return flatten(", ".join(str(item) for item in value), limit=MAX_CELL_CHARS)
    if isinstance(value, Mapping):
        text = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
        return flatten(text, limit=MAX_CELL_CHARS)
    return flatten(value, limit=MAX_CELL_CHARS)


def column_config(columns: Sequence[Column], *, opens: bool = False) -> dict[str, Any]:
    """Return the ``st.dataframe`` column configuration: definitions and the link."""
    config: dict[str, Any] = {}
    if opens:
        config[OPEN_COLUMN] = st.column_config.LinkColumn(
            OPEN_COLUMN, help=define(OPEN_COLUMN), display_text=OPEN_TEXT
        )
    for _key, label in columns:
        text = define(label)
        if text:
            config[label] = st.column_config.Column(label, help=text)
    return config


def table_data(
    rows: Sequence[Mapping[str, object]],
    columns: Sequence[Column],
    urls: Sequence[str | None] | None = None,
) -> dict[str, list[Any]]:
    """Return the table's columns of plain cells, the link column first."""
    data: dict[str, list[Any]] = {}
    if urls is not None:
        data[OPEN_COLUMN] = list(urls)
    for key, label in columns:
        data[label] = [cell(row.get(key)) for row in rows]
    return data


def table(
    rows: Sequence[Mapping[str, object]],
    columns: Sequence[Column],
    *,
    caption: str | None = None,
    urls: Sequence[str | None] | None = None,
    height: int | Literal["auto"] = "auto",
) -> None:
    """Draw rows as a plain-text table (also the twin of a chart or graph).

    ``urls[i]`` is the page row ``i`` opens; given, the table starts with an
    ``Open`` link column. Every column with a definition shows it as help.
    """
    if caption:
        st.caption(md_escape(caption, limit=MAX_PROSE_CHARS))
    st.dataframe(
        table_data(rows, columns, urls),
        hide_index=True,
        width="stretch",
        height=height,
        column_config=column_config(columns, opens=urls is not None),
    )


def chart_card(  # pylint: disable=too-many-arguments
    title: object,
    spec: dict[str, Any],
    rows: Sequence[Mapping[str, object]],
    columns: Sequence[Column],
    *,
    caption: object = None,
    note: object = None,
) -> None:
    """Draw a chart card: heading, caption, and Chart and Table tabs."""
    with st.container(border=True):
        heading(title)
        if caption:
            st.caption(md_escape(caption, limit=MAX_PROSE_CHARS))
        chart_tab, table_tab = st.tabs(["Chart", "Table"])
        with chart_tab:
            st.vega_lite_chart(
                spec=spec, theme=None, width="stretch", alt=flatten(title)
            )
            if note:
                st.caption(md_escape(note, limit=MAX_PROSE_CHARS))
        with table_tab:
            table(rows, columns)


def mermaid_problem(body: object) -> str | None:
    """Return why a Mermaid source must not be drawn, or None when it may be."""
    if not isinstance(body, str) or not body.strip():
        return "is empty"
    checks = (
        (len(body) > MAX_MERMAID_CHARS, "is too large to draw"),
        ("`" in body, "holds a backtick"),
        ("%%{" in body, "holds an init directive"),
        (_CLICK_LINE.search(body) is not None, "holds a click directive"),
        ("javascript:" in body.lower(), "holds a script URL"),
    )
    return next((reason for failed, reason in checks if failed), None)


def clean_alt(text: object, fallback: str) -> str:
    """Return a one-line accessible name for a graph (no backticks, capped)."""
    alt = " ".join(flatten(text, limit=MAX_ALT_CHARS).replace("`", " ").split())
    return alt or " ".join(flatten(fallback).split()) or "Graph"


def mmd_file_name(model: Mapping[str, object]) -> str:
    """Return the download file name of a graph's Mermaid source."""
    kind = model.get("kind")
    graph_id = model.get("graph_id")
    kind_part = kind if isinstance(kind, str) and kind in GRAPH_KINDS else "graph"
    id_part = (
        graph_id
        if isinstance(graph_id, str) and GRAPH_ID_PATTERN.match(graph_id)
        else "source"
    )
    return f"{kind_part}-{id_part}.mmd"


def graph_table(model: Mapping[str, Any]) -> None:
    """Draw a graph model's table twin."""
    twin = model.get("table")
    if not isinstance(twin, Mapping):
        st.warning("This graph has no table view.")
        return
    columns = [
        (str(col.get("key")), flatten(col.get("label")) or str(col.get("key")))
        for col in twin.get("columns") or []
        if isinstance(col, Mapping)
    ]
    rows = [row for row in twin.get("rows") or [] if isinstance(row, Mapping)]
    table(rows, columns, caption=flatten(twin.get("caption")) or None)


def graph_panel(graphs: Graphs, model: GraphModel, *, key: str) -> None:
    """Draw one graph: Mermaid with alt text, its table twin, and a .mmd download."""
    title = flatten(model.get("title")) or "Graph"
    with st.container(border=True):
        heading(title)
        try:
            body: str | None = graphs.render_mermaid(model)
        except Exception:  # pylint: disable=broad-exception-caught
            LOG.exception("mermaid rendering failed: %s", key)
            body = None
        problem = "could not be rendered" if body is None else mermaid_problem(body)
        graph_tab, table_tab = st.tabs(["Graph", "Table"])
        with graph_tab:
            if problem is None and body is not None:
                st.mermaid_chart(body, alt=clean_alt(model.get("alt"), title))
            else:
                # Too large or empty is expected on a big session; a refused
                # directive is worth a warning.
                notice = st.info if problem in EXPECTED_PROBLEMS else st.warning
                notice(
                    f"Graph not drawn: its Mermaid source {problem}. "
                    "The Table tab holds the same facts."
                )
            legend = LEGENDS.get(str(model.get("kind")), "")
            if legend:
                st.caption(md_escape(legend, limit=MAX_PROSE_CHARS))
        with table_tab:
            graph_table(model)
        if problem is None and body is not None:
            st.download_button(
                "Download .mmd",
                data=body,
                file_name=mmd_file_name(model),
                mime="text/plain",
                key=f"mmd-{key}",
                on_click="ignore",
            )


def show_graph(
    label: str, build: Callable[[], GraphModel], graphs: Graphs, key: str
) -> None:
    """Build a graph through the Graphs Protocol and draw it; show any failure."""
    model = safe(label, build)
    if model is not None:
        graph_panel(graphs, model, key=key)


def breadcrumb(*parts: tuple[str, object, Mapping[str, str | None]]) -> None:
    """Draw a row of drill-down links: (page key, label, query parameters)."""
    with st.container(horizontal=True):
        for page, label, params in parts:
            link(page, label, **params)


def metric(
    column: Any,
    label: str,
    value: object,
    delta: str | None = None,
    *,
    tip: str | None = None,
) -> None:
    """Draw a stat tile; the label is escaped because some labels come from data.

    The tile's hover tip is ``tip``, else the label's definition.
    """
    column.metric(
        md_escape(label),
        flatten(value, limit=80),
        delta=delta,
        help=tip or define(label),
    )
