"""Session page: one Claude Code session's agent tree, sub-agents, and tools.

``/session`` lists recent sessions; ``/session?session=<session_id>`` shows a
live status strip, the session tree as a Mermaid graph from the ``Graphs``
Protocol (``inferred`` links dashed, ``ambiguous`` sub-agents hanging from the
parent through a marked "unresolved" node), the lineage table that lists each
link's method (sub-agents with neither a type nor a spawning call hidden
behind a toggle), and the tool calls with a search box, a tool filter, and a
one-line summary.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from typing import TYPE_CHECKING, Final

import streamlit as st

from crewdash.ui.backend import Backend
from crewdash.ui.lists import session_table
from crewdash.ui.nav import link, param
from crewdash.ui.text import (
    DASH,
    fmt_bytes,
    fmt_compact,
    fmt_cost,
    fmt_duration,
    fmt_group,
    fmt_of,
    fmt_time,
    fmt_time_short,
    md_escape,
    short_id,
    status_label,
)
from crewdash.ui.widgets import (
    LIVE_SECONDS,
    QueryFailed,
    breadcrumb,
    definitions_popover,
    fetch,
    heading,
    metric,
    require_backend,
    safe,
    show_graph,
    status_tile,
    table,
)

if TYPE_CHECKING:
    from contracts.interfaces import AgentLink, SessionSummary, ToolCall

UNRESOLVED: Final[str] = "unresolved"
EDGE_STYLE: Final[dict[str, str]] = {
    "trace": "solid",
    "hook": "solid",
    "transcript": "solid",
    "inferred": "dashed",
    "ambiguous": "dashed, through an 'unresolved' node",
}
LINK_COLUMNS = [
    ("agent", "Sub-agent"),
    ("type", "Agent type"),
    ("parent", "Parent"),
    ("method", "Link method"),
    ("edge", "Edge in the graph"),
    ("spawn", "Spawning tool call"),
    ("candidates", "Candidate calls"),
    ("spawned", "Spawned"),
    ("ended", "Ended"),
]
TOOL_COLUMNS = [
    ("tool", "Tool"),
    ("agent", "Agent"),
    ("outcome", "Outcome"),
    ("started", "Started"),
    ("duration", "Duration"),
    ("input", "Input size"),
    ("response", "Response size"),
    ("flags", "Flags"),
]
KEY_SHOW_BARE: Final[str] = "session_show_bare_agents"
KEY_TOOL_SEARCH: Final[str] = "session_tool_search"
KEY_TOOLS: Final[str] = "session_tools"
TOP_TOOLS: Final[int] = 3
TABLE_HEIGHT: Final[int] = 420
"""Pixel height of the tool-call table: it scrolls instead of growing."""


def render() -> None:
    """Draw the Session page."""
    backend = require_backend()
    session_id = param("session")
    if session_id is None:
        st.title("Sessions")
        _list(backend)
        return
    try:
        session = fetch("The session", lambda: backend.queries.session(session_id))
    except QueryFailed:
        return
    if session is None:
        st.title("Session")
        st.warning("No session has this id.")
        link("overview", "Back to the overview")
        return
    crumbs: list[tuple[str, object, dict[str, str | None]]] = [
        ("overview", "Overview", {})
    ]
    if session["run_key"]:
        run_crumb: dict[str, str | None] = {"run": session["run_key"]}
        crumbs.append(("run", f"Run {session['run_id']}", run_crumb))
    breadcrumb(*crumbs)
    st.title(f"Session {md_escape(short_id(session['session_id']))}")
    st.caption(md_escape(_context(session)))
    live_session(backend, session_id)
    links = (
        safe("The lineage links", lambda: backend.queries.agent_links(session_id)) or []
    )
    tools = safe("The tool calls", lambda: backend.queries.tool_calls(session_id)) or []
    graphs = backend.graphs
    show_graph(
        "The session tree",
        lambda: graphs.session_tree(session, links, tools),
        graphs,
        f"session-{session_id}",
    )
    lineage_table(links)
    tool_table(tools)


def _context(session: SessionSummary) -> str:
    """Return the session's project, workflow, attribution, and version."""
    parts = [
        session["project"] or "no project",
        session["workflow"] or "no workflow",
        f"attribution: {session['attribution'] or 'none'}",
        f"Claude Code {session['claude_version']}" if session["claude_version"] else "",
        f"sources: {', '.join(session['sources'])}" if session["sources"] else "",
    ]
    return " · ".join(part for part in parts if part)


@st.fragment(run_every=LIVE_SECONDS)
def live_session(backend: Backend, session_id: str) -> None:
    """Live strip: state, agents, tool calls, failures, tokens, cost."""
    session = safe("The session status", lambda: backend.queries.session(session_id))
    if session is None:
        return
    columns = st.columns(4)
    agents = fmt_of(session["agents_open"], session["agents_launched"])
    values = [
        ("Agents open / launched", agents),
        ("Tool calls", fmt_group(session["tool_calls"])),
        ("Tool failures", fmt_group(session["tool_failures"])),
        ("Permission denials", fmt_group(session["permission_denials"])),
        ("Tokens", fmt_compact(session["input_tokens"] + session["output_tokens"])),
        ("Cost", fmt_cost(session["cost_usd"])),
        ("Last event", fmt_time_short(session["last_event_at"])),
    ]
    status_tile(columns[0], "State", session["state"])
    for index, (label, value) in enumerate(values, start=1):
        metric(columns[index % 4], label, value)
    definitions_popover(["State", *(label for label, _value in values)])


def link_rows(links: Sequence[AgentLink]) -> list[dict[str, object]]:
    """Return one lineage row per sub-agent, naming its link method and edge."""
    rows: list[dict[str, object]] = []
    for item in links:
        method = item["link_method"]
        parent = item["parent_agent_id"] or "main agent"
        if method == "ambiguous":
            parent = f"{parent} (via '{UNRESOLVED}')"
        rows.append(
            {
                "agent": item["agent_id"],
                "type": item["agent_type"],
                "parent": parent,
                "method": method,
                "edge": EDGE_STYLE.get(method, "solid"),
                "spawn": item["spawn_tool_use_id"] or DASH,
                "candidates": len(item["candidate_tool_use_ids"]),
                "spawned": fmt_time(item["spawned_at"]),
                "ended": fmt_time(item["ended_at"]),
            }
        )
    return rows


def is_bare(item: AgentLink) -> bool:
    """Return True for a sub-agent known only from a stop event.

    Claude Code's internal summary agents stop without ever starting as a
    sub-agent: no agent type, no spawning call, no candidate. They outnumber
    the real sub-agents, so the table hides them unless asked.
    """
    return not (
        item["agent_type"]
        or item["spawn_tool_use_id"]
        or item["candidate_tool_use_ids"]
    )


def lineage_table(links: Sequence[AgentLink]) -> None:
    """The lineage table: each sub-agent's parent and link method."""
    with st.container(border=True):
        heading(
            "Sub-agent lineage",
            tip="Every sub-agent the session launched and how its parent was found.",
        )
        st.caption(
            "Link method, strongest first: trace, hook, transcript, inferred "
            "(timing; drawn dashed), ambiguous (two or more spawns in the window; "
            "the parent's spawning call is never guessed)."
        )
        if not links:
            st.caption("This session launched no sub-agent.")
            return
        bare = [item for item in links if is_bare(item)]
        shown = list(links)
        if bare:
            wanted = st.toggle(
                f"Show {fmt_group(len(bare))} sub-agents with no type and no "
                "spawning call (internal summary agents)",
                key=KEY_SHOW_BARE,
            )
            if not wanted:
                shown = [item for item in links if not is_bare(item)]
        if not shown:
            st.caption("Every sub-agent of this session is hidden by the toggle.")
            return
        table(link_rows(shown), LINK_COLUMNS)


def tool_rows(tools: Sequence[ToolCall]) -> list[dict[str, object]]:
    """Return the tool-call table rows (sizes and flags only; never content)."""
    return [
        {
            "tool": call["tool_name"],
            "agent": call["agent_id"] or "main agent",
            "outcome": status_label(call["outcome"]),
            "started": fmt_time(call["started_at"]),
            "duration": fmt_duration(call["duration_seconds"]),
            "input": fmt_bytes(call["tool_input_bytes"]),
            "response": fmt_bytes(call["tool_response_bytes"]),
            "flags": _flags(call),
        }
        for call in tools
    ]


def tool_summary(tools: Sequence[ToolCall]) -> str:
    """Return one line: calls, failures, and the most-called tools."""
    failures = sum(1 for call in tools if call["outcome"] != "success")
    top = Counter(call["tool_name"] for call in tools).most_common(TOP_TOOLS)
    named = ", ".join(f"{name} {fmt_group(count)}" for name, count in top)
    summary = f"{fmt_group(len(tools))} calls, {fmt_group(failures)} not successful"
    return summary + (f"; most called: {named}" if named else "")


def matching_tools(
    tools: Sequence[ToolCall], search: str, names: Sequence[str]
) -> list[ToolCall]:
    """Return the calls whose tool, agent, outcome, or flags hold ``search``."""
    needle = search.strip().lower()
    kept = []
    for call in tools:
        if names and call["tool_name"] not in names:
            continue
        haystack = " ".join(
            [call["tool_name"], call["agent_id"] or "main agent", call["outcome"]]
            + [_flags(call)]
        ).lower()
        if needle and needle not in haystack:
            continue
        kept.append(call)
    return kept


def tool_table(tools: Sequence[ToolCall]) -> None:
    """The session's tool calls with a search box, a tool filter, and a summary."""
    with st.container(border=True):
        heading(
            "Tool calls",
            tip="Every tool call the hooks saw; content is never stored, only sizes.",
        )
        if not tools:
            st.caption("No tool call is recorded for this session.")
            return
        st.caption(md_escape(tool_summary(tools)))
        search_col, tools_col = st.columns([1, 2])
        search = search_col.text_input(
            "Search tool calls",
            key=KEY_TOOL_SEARCH,
            placeholder="tool, agent, outcome, or flag",
        )
        names = tools_col.multiselect(
            "Tools",
            sorted({call["tool_name"] for call in tools}),
            key=KEY_TOOLS,
            placeholder="Every tool",
        )
        shown = matching_tools(tools, search, names)
        if len(shown) < len(tools):
            st.caption(
                f"{fmt_group(len(shown))} of {fmt_group(len(tools))} calls shown."
            )
        if not shown:
            st.caption("No tool call matches.")
            return
        table(tool_rows(shown), TOOL_COLUMNS, height=TABLE_HEIGHT)


def _flags(call: ToolCall) -> str:
    """Return a tool call's screening flags as words."""
    flags = []
    if call["injection_flag"]:
        flags.append("▲ instruction-shaped text")
    if call["sensitive_path_flag"]:
        flags.append("▲ sensitive path")
    return ", ".join(flags) or DASH


def _list(backend: Backend) -> None:
    """Recent sessions; each row opens its Session page."""
    sessions = safe("The session list", lambda: backend.queries.sessions(limit=100))
    if sessions is not None:
        session_table(sessions, "Recent sessions", "No session has been seen yet.")
