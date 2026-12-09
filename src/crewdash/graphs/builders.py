"""Build the contracts/graph.schema.json model from query results.

Four graphs: the declared and observed graphs of a run, a session's agent tree,
and the Compose services graph. Node ids (``n<k>``) and edge ids (``e<k>``) are
generated; labels hold plain text only (control characters removed, capped);
the renderer escapes them. Every graph carries an ``alt`` text and a table twin
with the same facts. Status is a glyph plus a word, never color.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, cast

from crewdash.common.columns import STEP_TABLE_LABELS
from crewdash.graphs.escape import MAX_LABEL_CHARS, plain_label
from crewdash.queries.timefmt import graph_stamp, iso_required, parse_stamp, utcnow

if TYPE_CHECKING:
    from contracts.interfaces import (
        AgentLink,
        GraphEdge,
        GraphModel,
        GraphNode,
        PipelineHealth,
        RunSummary,
        SessionSummary,
        StepRow,
        ToolCall,
    )

SCHEMA_VERSION: Final[str] = "1.0.0"
MAX_NODES: Final[int] = 2000
MAX_EDGES: Final[int] = 5000
TITLE_MAX: Final[int] = 120
ALT_MAX: Final[int] = 1000
CAPTION_MAX: Final[int] = 200
KEY_SEPARATOR: Final[str] = "\x1f"

GLYPHS: Final[Mapping[str, str]] = {
    "pending": "○",
    "running": "▶",
    "done": "●",
    "failed": "✕",
    "blocked": "■",
    "skipped": "◌",
    "active": "▶",
    "ended": "●",
    "success": "●",
    "failure": "✕",
    "denied": "■",
    "healthy": "●",
    "unhealthy": "✕",
    "starting": "▶",
    "stopped": "◌",
    "unknown": "○",
}
"""Each node status's glyph: the dashboard's own set (``crewdash.ui.tokens``), so
a status looks the same in a graph and in a table (a ui test checks it)."""
STEP_STATUSES: Final[frozenset[str]] = frozenset(
    {"pending", "running", "done", "failed", "blocked", "skipped"}
)
RUN_STATUS: Final[Mapping[str, str]] = {
    "running": "running",
    "complete": "done",
    "blocked": "blocked",
    "failed": "failed",
    "abandoned": "stopped",
}
SESSION_STATUS: Final[Mapping[str, str]] = {"active": "active", "ended": "ended"}
HEALTH_STATUS: Final[Mapping[str, str]] = {
    "ok": "healthy",
    "warn": "unhealthy",
    "error": "unhealthy",
}
HEALTH_RANK: Final[Mapping[str, int]] = {"ok": 0, "unknown": 1, "warn": 2, "error": 3}
STORE_SERVICE: Final[str] = "clickhouse"
STORE_ANSWERED: Final[str] = "answering queries"
"""The store's word when it has no check of its own but returned the readings."""
NOT_CHECKED: Final[str] = "not checked"
"""A service's word when no health check covers it."""
SERVICES: Final[tuple[str, ...]] = (
    "collector",
    "intake",
    "ingest",
    "clickhouse",
    "sealer",
    "detect",
    "api",
    "ui",
)
SERVICE_LINKS: Final[tuple[tuple[str, str, str], ...]] = (
    ("collector", "clickhouse", "OTLP rows"),
    ("collector", "ingest", "OTLP spool"),
    ("intake", "ingest", "hook spool"),
    ("collector", "sealer", "OTLP spool"),
    ("intake", "sealer", "hook spool"),
    ("ingest", "clickhouse", "inserts"),
    ("clickhouse", "detect", "queries"),
    ("detect", "clickhouse", "detections"),
    ("clickhouse", "api", "reads"),
    ("clickhouse", "ui", "reads"),
)
WEAK_LINKS: Final[frozenset[str]] = frozenset({"inferred", "ambiguous"})


def graph_key(*parts: str) -> str:
    """Return 16 hex characters of SHA-256 over parts joined by U+001F.

    Identical to ``contracts.interfaces.derive_key`` (a test checks it), kept
    here so the graph builder needs no import of the contracts directory.
    """
    joined = KEY_SEPARATOR.join(parts).encode("utf-8")
    return hashlib.sha256(joined).hexdigest()[:16]


def duration_text(seconds: float | None) -> str:
    """Return a compact duration such as ``1h02m`` or ``18m47s``."""
    if seconds is None:
        return ""
    total = int(round(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def status_label(status: str, text: str) -> str:
    """Return ``<glyph> <text> - <status>``, so status never relies on color."""
    return f"{GLYPHS.get(status, GLYPHS['unknown'])} {text} - {status}"


class _Builder:
    """Accumulates nodes and edges with generated ids and the size caps."""

    def __init__(self) -> None:
        """Start an empty graph."""
        self.nodes: list[GraphNode] = []
        self.edges: list[GraphEdge] = []
        self.dropped = 0

    def node(  # pylint: disable=too-many-arguments
        self,
        label: str,
        kind: str,
        status: str,
        *,
        declared: bool = True,
        parent: str | None = None,
        started: object = None,
        ended: object = None,
        duration: float | None = None,
        retries: int | None = None,
    ) -> str | None:
        """Add a node and return its id, or None when the node cap is reached."""
        if len(self.nodes) >= MAX_NODES:
            self.dropped += 1
            return None
        node_id = f"n{len(self.nodes)}"
        self.nodes.append(
            cast(
                "GraphNode",
                {
                    "id": node_id,
                    "label": plain_label(label, MAX_LABEL_CHARS),
                    "kind": kind,
                    "status": status if status in GLYPHS else "unknown",
                    "declared": declared,
                    "parent": parent,
                    "started": graph_stamp(started),
                    "ended": graph_stamp(ended),
                    "duration_seconds": (
                        duration if duration is not None and duration >= 0 else None
                    ),
                    "retries": (
                        retries if retries is not None and retries >= 0 else None
                    ),
                },
            )
        )
        return node_id

    def edge(  # pylint: disable=too-many-arguments
        self,
        source: str | None,
        target: str | None,
        kind: str,
        style: str,
        *,
        label: str = "",
        duration: float | None = None,
        retries: int | None = None,
        gate_wait: float | None = None,
        link_method: str | None = None,
    ) -> None:
        """Add an edge between two existing nodes (skipped when either is missing)."""
        if source is None or target is None:
            return
        if len(self.edges) >= MAX_EDGES:
            self.dropped += 1
            return
        self.edges.append(
            cast(
                "GraphEdge",
                {
                    "id": f"e{len(self.edges)}",
                    "source": source,
                    "target": target,
                    "kind": kind,
                    "style": style,
                    "label": plain_label(label, MAX_LABEL_CHARS),
                    "duration_seconds": (
                        duration if duration is not None and duration >= 0 else None
                    ),
                    "retries": (
                        retries if retries is not None and retries >= 0 else None
                    ),
                    "gate_wait_seconds": (
                        gate_wait if gate_wait is not None and gate_wait >= 0 else None
                    ),
                    "link_method": link_method,
                },
            )
        )

    def model(  # pylint: disable=too-many-arguments
        self,
        *,
        kind: str,
        title: str,
        alt: str,
        direction: str,
        scope: tuple[str | None, str | None],
        caption: str,
        columns: Sequence[tuple[str, str]],
        rows: Sequence[Mapping[str, Any]],
        now: datetime | None,
    ) -> GraphModel:
        """Return the finished graph model."""
        if self.dropped:
            alt = f"{alt} {self.dropped} items were not drawn; the table lists all."
        run_key, session_id = scope
        return cast(
            "GraphModel",
            {
                "schema_version": SCHEMA_VERSION,
                "graph_id": "g" + graph_key(kind, run_key or "", session_id or ""),
                "kind": kind,
                "title": plain_label(title, TITLE_MAX),
                "alt": plain_label(alt, ALT_MAX) or plain_label(title, ALT_MAX),
                "direction": direction,
                "generated_at": iso_required(now or utcnow()),
                "scope": {"run_key": run_key, "session_id": session_id},
                "nodes": self.nodes,
                "edges": self.edges,
                "table": {
                    "caption": plain_label(caption, CAPTION_MAX),
                    "columns": [
                        {"key": key, "label": plain_label(text, MAX_LABEL_CHARS)}
                        for key, text in columns
                    ],
                    "rows": [
                        {key: _scalar(row.get(key)) for key, _ in columns}
                        for row in rows
                    ],
                },
            },
        )


def _scalar(value: object) -> str | int | float | bool | None:
    """Return a JSON scalar for a table cell; text is made plain."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return plain_label(value, 400)


def _run_name(run: RunSummary) -> str:
    """Return a short run caption from meta fields."""
    return f"{run['workflow_title'] or run['workflow']} run {run['run_id']}"


def _step_text(step: StepRow) -> str:
    """Return ``<step id> <name>`` without repeating the id."""
    if step["name"] and step["name"] != step["step_id"]:
        return f"{step['step_id']} {step['name']}"
    return step["step_id"]


def _step_status(step: StepRow) -> str:
    """Return a node status for a step."""
    return step["status"] if step["status"] in STEP_STATUSES else "unknown"


def declared_graph(
    run: RunSummary, steps: Sequence[StepRow], now: datetime | None = None
) -> GraphModel:
    """Return the declared graph: steps and sub-steps in declared order."""
    builder = _Builder()
    run_node = builder.node(
        _run_name(run),
        "run",
        RUN_STATUS.get(run["status"], "unknown"),
        started=run["started"],
        ended=run["ended"],
        duration=run["duration_seconds"],
    )
    declared = [step for step in steps if step["declared"]]
    source = "run.json steps"
    if not declared:
        declared = list(steps)
        source = "the ledger, as the run has no run record"
    previous = run_node
    substeps = 0
    for step in sorted(declared, key=lambda item: item["position"]):
        node_id = builder.node(
            _step_text(step),
            "step",
            _step_status(step),
            declared=step["declared"],
            started=step["started"],
            ended=step["ended"],
            duration=step["duration_seconds"],
            retries=step["retries"],
        )
        builder.edge(
            previous, node_id, "sequence", "solid" if step["declared"] else "dashed"
        )
        previous = node_id or previous
        for name in step["nodes"]:
            sub = builder.node(
                name,
                "substep",
                _step_status(step),
                declared=step["declared"],
                parent=node_id,
            )
            builder.edge(node_id, sub, "contains", "dotted")
            substeps += 1
    rows = [
        {
            "position": step["position"],
            "step": step["step_id"],
            "name": step["name"],
            "status": step["status"],
            "declared": step["declared"],
            "substeps": ", ".join(step["nodes"]),
        }
        for step in declared
    ]
    return builder.model(
        kind="declared",
        title=f"Declared graph: {_run_name(run)}",
        alt=(
            f"Declared graph of {_run_name(run)}, workflow {run['workflow']}: "
            f"{len(declared)} steps in declared order from {source}, "
            f"with {substeps} sub-steps."
        ),
        direction="TD",
        scope=(run["run_key"], None),
        caption=f"Declared steps of {_run_name(run)}",
        columns=(
            ("position", "Position"),
            *STEP_TABLE_LABELS,
            ("substeps", "Sub-steps"),
        ),
        rows=rows,
        now=now,
    )


def _observed_order(step: StepRow) -> tuple[bool, str, int]:
    """Sort key: steps by observed start, unstarted ones last in declared order."""
    started = parse_stamp(step["started"])
    return (started is None, iso_required(started) if started else "", step["position"])


def observed_graph(  # pylint: disable=too-many-locals
    run: RunSummary, steps: Sequence[StepRow], now: datetime | None = None
) -> GraphModel:
    """Return the observed graph: status, durations, retries, and gate waits.

    Steps follow their observed start order; steps the run never declared are
    drawn with a distinct shape and dashed edges (the DET-17 conformance view).
    """
    builder = _Builder()
    run_status = RUN_STATUS.get(run["status"], "unknown")
    run_node = builder.node(
        status_label(run_status, _run_name(run)),
        "run",
        run_status,
        started=run["started"],
        ended=run["ended"],
        duration=run["duration_seconds"],
    )
    ordered = sorted(steps, key=_observed_order)
    previous = run_node
    undeclared = 0
    for step in ordered:
        status = _step_status(step)
        text = _step_text(step)
        if not step["declared"]:
            text = f"undeclared {text}"
            undeclared += 1
        duration = duration_text(step["duration_seconds"])
        node_id = builder.node(
            status_label(status, f"{text}{', ' + duration if duration else ''}"),
            "step",
            status,
            declared=step["declared"],
            started=step["started"],
            ended=step["ended"],
            duration=step["duration_seconds"],
            retries=step["retries"],
        )
        facts = [duration] if duration else []
        if step["retries"]:
            facts.append(f"{step['retries']} retries")
        if step["gate_wait_seconds"]:
            facts.append(f"gate {duration_text(step['gate_wait_seconds'])}")
        builder.edge(
            previous,
            node_id,
            "sequence",
            "solid" if step["declared"] else "dashed",
            label=", ".join(facts),
            duration=step["duration_seconds"],
            retries=step["retries"],
            gate_wait=step["gate_wait_seconds"],
        )
        if step["retries"]:
            builder.edge(
                node_id,
                node_id,
                "retry",
                "dashed",
                label=f"retry x{step['retries']}",
                retries=step["retries"],
            )
        previous = node_id or previous
        for name in step["nodes"]:
            sub = builder.node(
                name, "substep", status, declared=step["declared"], parent=node_id
            )
            builder.edge(node_id, sub, "contains", "dotted")
    rows = [
        {
            "position": step["position"],
            "step": step["step_id"],
            "name": step["name"],
            "status": step["status"],
            "declared": step["declared"],
            "started": step["started"],
            "ended": step["ended"],
            "duration_seconds": step["duration_seconds"],
            "retries": step["retries"],
            "gate_wait_seconds": step["gate_wait_seconds"],
            "errors": step["errors"],
        }
        for step in ordered
    ]
    return builder.model(
        kind="observed",
        title=f"Observed graph: {_run_name(run)}",
        alt=(
            f"Observed graph of {_run_name(run)}, status {run['status']}: "
            f"{len(ordered)} steps in observed order, {undeclared} not declared; "
            "edges carry durations, retries, and gate waits."
        ),
        direction="TD",
        scope=(run["run_key"], None),
        caption=f"Observed steps of {_run_name(run)}",
        columns=(
            ("position", "Position"),
            *STEP_TABLE_LABELS,
            ("started", "Started"),
            ("ended", "Ended"),
            ("duration_seconds", "Duration (s)"),
            ("retries", "Retries"),
            ("gate_wait_seconds", "Gate wait (s)"),
            ("errors", "Errors"),
        ),
        rows=rows,
        now=now,
    )


class _Tree:  # pylint: disable=too-few-public-methods
    """Resolves agent ids to nodes in a session tree."""

    def __init__(
        self, builder: _Builder, session_node: str | None, main: str | None
    ) -> None:
        """Hold the builder and the session and main-agent nodes."""
        self.builder = builder
        self.session_node = session_node
        self.main = main
        self.agents: dict[str, str | None] = {}

    def unresolved(self, parent: str | None, text: str) -> str | None:
        """Add an 'unresolved' node under ``parent`` (or the session)."""
        node_id = self.builder.node(text, "unresolved", "unknown")
        self.builder.edge(parent or self.session_node, node_id, "contains", "dotted")
        return node_id

    def agent(self, agent_id: str) -> str | None:
        """Return an agent's node; an unknown agent hangs from an unresolved node."""
        if not agent_id:
            return self.main
        if agent_id not in self.agents:
            holder = self.unresolved(None, "unresolved parent, no lineage link")
            node_id = self.builder.node(f"agent {agent_id[:24]}", "agent", "unknown")
            self.builder.edge(holder, node_id, "spawn", "dashed", label="no link")
            self.agents[agent_id] = node_id
        return self.agents[agent_id]


def session_tree(  # pylint: disable=too-many-locals
    session: SessionSummary,
    links: Sequence[AgentLink],
    tools: Sequence[ToolCall],
    now: datetime | None = None,
) -> GraphModel:
    """Return a session's agent tree with its tool calls grouped per agent and tool.

    Each sub-agent hangs from its parent by a spawn edge labelled with the link
    method (dashed for inferred links). An ambiguous sub-agent hangs from an
    'unresolved' node, so its parent is never guessed.
    """
    builder = _Builder()
    state = SESSION_STATUS.get(session["state"], "unknown")
    session_id = session["session_id"]
    session_node = builder.node(
        status_label(state, f"session {session_id[:12]} {session['state']}"),
        "session",
        state,
        started=session["started_at"],
        ended=session["ended_at"],
    )
    main = builder.node(
        f"main agent {session['main_model']}".strip(),
        "main_agent",
        state,
        parent=session_node,
    )
    builder.edge(session_node, main, "contains", "dotted")
    tree = _Tree(builder, session_node, main)
    ordered = sorted(
        links, key=lambda link: (link["spawned_at"] or "", link["agent_id"])
    )
    for link in ordered:
        status = "ended" if link["ended_at"] else "active"
        tree.agents[link["agent_id"]] = builder.node(
            status_label(
                status, f"{link['agent_type'] or 'agent'} {link['agent_id'][:24]}"
            ),
            "agent",
            status,
            started=link["spawned_at"],
            ended=link["ended_at"],
        )
    for link in ordered:
        child = tree.agents[link["agent_id"]]
        method = link["link_method"]
        parent_id = link["parent_agent_id"]
        known_parent = tree.agents.get(parent_id) if parent_id else main
        if method == "ambiguous":
            candidates = len(link["candidate_tool_use_ids"])
            parent = tree.unresolved(
                tree.agents.get(parent_id) if parent_id else None,
                f"unresolved parent, {candidates} candidate spawns",
            )
        elif parent_id and parent_id not in tree.agents:
            parent = tree.unresolved(None, f"unresolved parent {parent_id[:24]}")
        else:
            parent = known_parent
        builder.edge(
            parent,
            child,
            "spawn",
            "dashed" if method in WEAK_LINKS else "solid",
            label=method,
            link_method=method,
        )
    groups: dict[tuple[str, str], dict[str, int]] = {}
    for call in tools:
        group = groups.setdefault(
            (call["agent_id"], call["tool_name"] or "tool"),
            {"calls": 0, "failure": 0, "denied": 0, "open": 0},
        )
        group["calls"] += 1
        if call["outcome"] in ("failure", "denied", "open"):
            group[call["outcome"]] += 1
    for (agent_id, tool_name), group in groups.items():
        status = (
            "failure"
            if group["failure"]
            else (
                "denied"
                if group["denied"]
                else "running" if group["open"] else "success"
            )
        )
        extra = f", {group['failure']} failed" if group["failure"] else ""
        node_id = builder.node(
            status_label(status, f"{tool_name} x{group['calls']}{extra}"),
            "tool",
            status,
        )
        builder.edge(
            tree.agent(agent_id),
            node_id,
            "call",
            "solid",
            label=f"{group['calls']} calls",
        )
    rows: list[dict[str, Any]] = [
        {
            "agent_id": link["agent_id"],
            "agent_type": link["agent_type"],
            "parent_agent_id": link["parent_agent_id"] or "main",
            "link_method": link["link_method"],
            "spawned_at": link["spawned_at"],
            "ended_at": link["ended_at"],
            "tool_calls": sum(
                group["calls"]
                for (agent, _), group in groups.items()
                if agent == link["agent_id"]
            ),
        }
        for link in ordered
    ]
    rows.insert(
        0,
        {
            "agent_id": "main",
            "agent_type": "main",
            "parent_agent_id": "",
            "link_method": "",
            "spawned_at": session["started_at"],
            "ended_at": session["ended_at"],
            "tool_calls": sum(
                group["calls"] for (agent, _), group in groups.items() if agent == ""
            ),
        },
    )
    ambiguous = sum(1 for link in links if link["link_method"] == "ambiguous")
    return builder.model(
        kind="session_tree",
        title=f"Agent tree: session {session_id[:12]}",
        alt=(
            f"Agent tree of session {session_id[:12]}, state {session['state']}: "
            f"main agent, {len(links)} sub-agents ({ambiguous} with an unresolved "
            f"parent), {len(tools)} tool calls in {len(groups)} groups."
        ),
        direction="LR",
        scope=(None, session_id),
        caption=f"Agents of session {session_id[:12]}",
        columns=(
            ("agent_id", "Agent"),
            ("agent_type", "Type"),
            ("parent_agent_id", "Parent"),
            ("link_method", "Link method"),
            ("spawned_at", "Spawned"),
            ("ended_at", "Ended"),
            ("tool_calls", "Tool calls"),
        ),
        rows=rows,
        now=now,
    )


def services_graph(  # pylint: disable=too-many-locals
    health: PipelineHealth, now: datetime | None = None
) -> GraphModel:
    """Return the Compose services graph with each service's worst health reading.

    A service no check covers says ``not checked``; the store says ``answering
    queries`` when it has no check of its own but returned the readings.
    """
    builder = _Builder()
    worst: dict[str, tuple[int, str, str]] = {}
    counts: dict[str, int] = {}
    for check in health["checks"]:
        service = check["component"].split(".", 1)[0]
        if service not in SERVICES:
            continue
        counts[service] = counts.get(service, 0) + 1
        rank = HEALTH_RANK.get(check["status"], 1)
        name = f"{check['component']}/{check['check_name']}"
        if service not in worst or rank > worst[service][0]:
            worst[service] = (rank, check["status"], name)
    nodes: dict[str, str | None] = {}
    rows = []
    for service in SERVICES:
        reading = worst.get(service)
        word = reading[1] if reading else NOT_CHECKED
        status = HEALTH_STATUS.get(word, "unknown")
        if reading is None and service == STORE_SERVICE and health["checks"]:
            word, status = STORE_ANSWERED, "healthy"
        nodes[service] = builder.node(
            status_label(status, f"{service} {word}"), "service", status
        )
        rows.append(
            {
                "service": service,
                "status": status,
                "reading": word,
                "worst_check": reading[2] if reading else "",
                "checks": counts.get(service, 0),
            }
        )
    for source, target, label in SERVICE_LINKS:
        builder.edge(nodes[source], nodes[target], "depends", "solid", label=label)
    tally: dict[str, int] = {}
    for row in rows:
        tally[str(row["status"])] = tally.get(str(row["status"]), 0) + 1
    summary = ", ".join(f"{count} {name}" for name, count in sorted(tally.items()))
    return builder.model(
        kind="services",
        title="Compose services and their health",
        alt=(
            "Services graph of the crew-dash stack, pipeline status "
            f"{health['status']}: {len(SERVICES)} services, {summary}."
        ),
        direction="LR",
        scope=(None, None),
        caption="Compose services, worst health reading each",
        columns=(
            ("service", "Service"),
            ("status", "Status"),
            ("reading", "Reading"),
            ("worst_check", "Worst check"),
            ("checks", "Checks"),
        ),
        rows=rows,
        now=now,
    )
