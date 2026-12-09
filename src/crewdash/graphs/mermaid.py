"""Render the graph model to Mermaid flowchart source.

The renderer emits a fixed vocabulary only: the ``flowchart`` header,
``accTitle`` and ``accDescr``, one node line per node, and one link line per
edge. Node and edge ids are checked against the generated-id patterns, shapes
and arrows come from fixed tables keyed by the model's enums, and every label
passes through ``escape_label``. No ``%%{init}%%``, ``click``, ``classDef``,
``style``, ``linkStyle``, or ``subgraph`` line is ever emitted, so nothing in
the data can change Mermaid's configuration, add a link, or inject CSS.
Status is carried by a glyph and a word in the label, never by color.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Final

from crewdash.graphs.escape import MAX_LABEL_CHARS, escape_label

if TYPE_CHECKING:
    from contracts.interfaces import GraphModel

NODE_ID: Final[re.Pattern[str]] = re.compile(r"^n[0-9]{1,6}$")
EDGE_ID: Final[re.Pattern[str]] = re.compile(r"^e[0-9]{1,6}$")
DIRECTIONS: Final[frozenset[str]] = frozenset({"TD", "LR"})
TITLE_MAX_CHARS: Final[int] = 120
ALT_MAX_CHARS: Final[int] = 1000

SHAPES: Final[Mapping[str, tuple[str, str]]] = {
    "run": ('(["', '"])'),
    "step": ('["', '"]'),
    "substep": ('("', '")'),
    "session": ('(["', '"])'),
    "main_agent": ('[["', '"]]'),
    "agent": ('["', '"]'),
    "unresolved": ('{"', '"}'),
    "tool": ('("', '")'),
    "service": ('["', '"]'),
}
UNDECLARED_SHAPE: Final[tuple[str, str]] = ('[/"', '"/]')
ARROWS: Final[Mapping[str, str]] = {"solid": "-->", "dashed": "-.->", "dotted": "-.-"}


def _checked(identifier: object, pattern: re.Pattern[str]) -> str:
    """Return a generated id, or raise ValueError when it is not one."""
    if not isinstance(identifier, str) or not pattern.match(identifier):
        raise ValueError("graph ids must be generated ids")
    return identifier


def render_mermaid(graph: GraphModel) -> str:
    """Return the Mermaid flowchart source of a graph model."""
    direction = graph["direction"] if graph["direction"] in DIRECTIONS else "TD"
    lines = [
        f"flowchart {direction}",
        f"    accTitle: {escape_label(graph['title'], TITLE_MAX_CHARS)}",
        f"    accDescr: {escape_label(graph['alt'], ALT_MAX_CHARS)}",
    ]
    for node in graph["nodes"]:
        node_id = _checked(node["id"], NODE_ID)
        opening, closing = (
            SHAPES.get(node["kind"], SHAPES["step"])
            if node["declared"]
            else UNDECLARED_SHAPE
        )
        label = escape_label(node["label"], MAX_LABEL_CHARS)
        lines.append(f"    {node_id}{opening}{label}{closing}")
    for edge in graph["edges"]:
        _checked(edge["id"], EDGE_ID)
        source = _checked(edge["source"], NODE_ID)
        target = _checked(edge["target"], NODE_ID)
        arrow = ARROWS.get(edge["style"], ARROWS["solid"])
        label = escape_label(edge["label"], MAX_LABEL_CHARS)
        if label:
            lines.append(f'    {source} {arrow}|"{label}"| {target}')
        else:
            lines.append(f"    {source} {arrow} {target}")
    return "\n".join(lines) + "\n"
