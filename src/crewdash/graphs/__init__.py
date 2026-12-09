"""Graph model building and Mermaid rendering (the ``Graphs`` Protocol).

``MermaidGraphs`` implements contracts/interfaces.py ``Graphs``: builders return
the contracts/graph.schema.json model, ``render_mermaid`` turns it into Mermaid
flowchart source, and ``escape_label`` is the one escaping function every label
passes through.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from typing import TYPE_CHECKING

from crewdash.graphs import builders
from crewdash.graphs.escape import escape_label as _escape_label
from crewdash.graphs.mermaid import render_mermaid as _render_mermaid
from crewdash.queries.timefmt import utcnow

if TYPE_CHECKING:
    from contracts.interfaces import (
        AgentLink,
        GraphModel,
        PipelineHealth,
        RunSummary,
        SessionSummary,
        StepRow,
        ToolCall,
    )


class MermaidGraphs:
    """Builds graph models and renders them to Mermaid."""

    def __init__(self, clock: Callable[[], datetime] = utcnow) -> None:
        """Create the builder; ``clock`` stamps ``generated_at`` (for tests)."""
        self._clock = clock

    def declared_graph(self, run: RunSummary, steps: Sequence[StepRow]) -> GraphModel:
        """Return the declared graph: steps and sub-steps in declared order."""
        return builders.declared_graph(run, steps, self._clock())

    def observed_graph(self, run: RunSummary, steps: Sequence[StepRow]) -> GraphModel:
        """Return the observed graph; undeclared nodes are dashed."""
        return builders.observed_graph(run, steps, self._clock())

    def session_tree(
        self,
        session: SessionSummary,
        links: Sequence[AgentLink],
        tools: Sequence[ToolCall],
    ) -> GraphModel:
        """Return a session's agent tree with its tool calls."""
        return builders.session_tree(session, links, tools, self._clock())

    def services_graph(self, health: PipelineHealth) -> GraphModel:
        """Return the Compose services graph with health."""
        return builders.services_graph(health, self._clock())

    def render_mermaid(self, graph: GraphModel) -> str:
        """Return the Mermaid flowchart source of a graph model."""
        return _render_mermaid(graph)

    def escape_label(self, text: str) -> str:
        """Return a label with every character outside the allow-list entity-coded."""
        return _escape_label(text)


__all__ = ["MermaidGraphs"]
