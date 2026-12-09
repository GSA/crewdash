"""Sub-agent lineage: one ``agent_links`` link per (session, sub-agent).

Sources, strongest first (Architecture, Agent lineage):

1. ``trace``: the sub-agent's span names its parent (``parent_agent_id``) or
   nests under the parent's ``Agent``/``Task`` tool span.
2. ``hook``: a ``SubagentStart`` that names its spawning ``tool_use_id``. Hooks
   do not send that field today, so this step never fires; the code
   path stays, guarded by the field's presence.
3. ``transcript``: the sub-agent transcript's ``parentLastUuid`` found in the
   parent's transcript.
4. ``inferred``: the one ``PreToolUse`` of ``Agent`` or ``Task`` (the tool was
   renamed from ``Task`` in v2.1.63) in the same session at most
   ``lineage_window_seconds`` before ``SubagentStart``. Two or more candidates
   give ``ambiguous`` with every candidate listed; none gives ``ambiguous``
   with no candidate. A parent is never guessed.

Every sub-agent known from any source (a sub-agent transcript file,
``SubagentStart``, ``SubagentStop``, a trace span) gets a row: with no answering
source it is ``ambiguous`` with no candidate and an empty parent
(``ensure_agent``), until a stronger source upgrades it.

A link is replaced only by a stronger one (``LINK_METHOD_RANK``); an equal-rank
offer replaces it only when it adds information. Every change emits the full
current link, and ``agent_links`` keeps the highest ``link_rank`` on merge, so
a later write can never downgrade a stored link. Links are keyed by
``(session_id, agent_id)`` with ``parent_agent_id`` ``''`` for the main agent,
so nested sub-agents form a tree.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

from crewdash.ingest.common import compact_json
from crewdash.ingest.ids import LINK_METHOD_RANK, SUBAGENT_TOOLS
from crewdash.ingest.sink import Batch, Row, batch_token

SESSION_IDLE_SECONDS: Final[float] = 6 * 3600.0
"""Sessions with no lineage input for this long are dropped from memory."""


@dataclass(frozen=True)
class Link:
    """One candidate lineage link."""

    method: str
    parent: str = ""
    spawn: str = ""
    candidates: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()

    @property
    def rank(self) -> int:
        """The strength of the link's source."""
        return LINK_METHOD_RANK[self.method]


@dataclass(frozen=True)
class Spawn:
    """A ``PreToolUse`` of the sub-agent tool."""

    tool_use_id: str
    caller: str
    ts: datetime | None
    event_id: str


@dataclass
class AgentState:
    """What is known about one sub-agent."""

    agent_type: str = ""
    spawned_at: datetime | None = None
    start_event: str = ""
    link: Link | None = None


@dataclass
class SessionState:
    """Lineage inputs of one session."""

    spawns: dict[str, Spawn] = field(default_factory=dict)
    closed: dict[str, datetime | None] = field(default_factory=dict)
    agents: dict[str, AgentState] = field(default_factory=dict)
    claimed: dict[str, str] = field(default_factory=dict)
    seen_events: set[str] = field(default_factory=set)
    last_seen: float = 0.0


class LineageResolver:
    """Resolve and upgrade sub-agent links from hooks, transcripts, and traces."""

    def __init__(
        self,
        window_seconds: float,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Infer links within ``window_seconds`` (``ingest.lineage_window_seconds``)."""
        self._window = window_seconds
        self._monotonic = monotonic
        self._sessions: dict[str, SessionState] = {}

    def _session(self, session_id: str) -> SessionState:
        """Return (creating) a session's state and mark it active."""
        state = self._sessions.setdefault(session_id, SessionState())
        state.last_seen = self._monotonic()
        return state

    def links(self, session_id: str) -> dict[str, Link]:
        """Return the current link of every sub-agent of a session."""
        state = self._sessions.get(session_id)
        if state is None:
            return {}
        return {aid: a.link for aid, a in state.agents.items() if a.link is not None}

    def prune(self) -> int:
        """Drop idle sessions; return how many were dropped."""
        cutoff = self._monotonic() - SESSION_IDLE_SECONDS
        idle = [sid for sid, s in self._sessions.items() if s.last_seen < cutoff]
        for sid in idle:
            del self._sessions[sid]
        return len(idle)

    # ------------------------------------------------------------------ hooks

    def observe_hook(self, row: Mapping[str, Any]) -> list[Row]:
        """Take one ``hook_events`` row; return any ``agent_links`` rows to write."""
        name = row.get("hook_event_name")
        session_id = str(row.get("session_id", ""))
        if not session_id:
            return []
        event_id = str(row.get("event_id", ""))
        state = self._session(session_id)
        if event_id and event_id in state.seen_events:
            return []
        if event_id:
            state.seen_events.add(event_id)
        return self._apply_hook(session_id, state, row, str(name or ""))

    def _apply_hook(
        self, session_id: str, state: SessionState, row: Mapping[str, Any], name: str
    ) -> list[Row]:
        """Apply one new hook event of a session to its lineage state."""
        event_id = str(row.get("event_id", ""))
        ts = row.get("ts_parsed")
        when = ts if isinstance(ts, datetime) else None
        tool_use_id = str(row.get("tool_use_id", "") or "")
        # A sub-agent PreToolUse without a tool_use_id matches no branch: no row.
        if (
            name == "PreToolUse"
            and row.get("tool_name") in SUBAGENT_TOOLS
            and tool_use_id
        ):
            state.spawns[tool_use_id] = Spawn(
                tool_use_id, str(row.get("agent_id", "") or ""), when, event_id
            )
            return self._reevaluate(session_id, state)
        if name in ("PostToolUse", "PostToolUseFailure") and tool_use_id:
            state.closed[tool_use_id] = when
            return []
        if name == "SubagentStart":
            return self._subagent_start(session_id, state, row, when, event_id)
        if name == "SubagentStop":
            agent_id = str(row.get("agent_id", "") or "")
            return self.ensure_agent(session_id, agent_id, (event_id,))
        return []

    def _subagent_start(  # pylint: disable=too-many-arguments
        self,
        session_id: str,
        state: SessionState,
        row: Mapping[str, Any],
        when: datetime | None,
        event_id: str,
    ) -> list[Row]:
        """Record a SubagentStart and link it by hook (guarded) or by timing."""
        agent_id = str(row.get("agent_id", "") or "")
        if not agent_id:
            return []
        agent = state.agents.setdefault(agent_id, AgentState())
        enriched = not agent.start_event
        agent.agent_type = str(row.get("agent_type", "") or "") or agent.agent_type
        agent.spawned_at = when
        agent.start_event = event_id
        emitted: list[Row] = []
        spawn_id = str(row.get("tool_use_id", "") or "")
        spawn = state.spawns.get(spawn_id) if spawn_id else None
        if spawn is not None:
            hook_link = Link(
                "hook",
                parent=spawn.caller,
                spawn=spawn.tool_use_id,
                evidence=_evidence(spawn.event_id, event_id),
            )
            emitted.extend(self._offer(session_id, state, agent_id, hook_link))
        inferred = self._infer(state, agent_id, agent)
        changed = self._offer(session_id, state, agent_id, inferred)
        emitted.extend(changed)
        if not emitted and enriched and agent.link is not None:
            emitted.append(self._row(session_id, agent_id, agent))
        return emitted

    def _infer(self, state: SessionState, agent_id: str, agent: AgentState) -> Link:
        """Return the timing link of a sub-agent from the spawns before its start."""
        start = agent.spawned_at
        timed: list[tuple[datetime, str, Spawn]] = []
        if start is not None:
            for spawn in state.spawns.values():
                if spawn.ts is None or spawn.caller == agent_id:
                    continue
                gap = (start - spawn.ts).total_seconds()
                if gap < 0 or gap > self._window:
                    continue
                closed = state.closed.get(spawn.tool_use_id)
                if closed is not None and closed < start:
                    continue
                owner = state.claimed.get(spawn.tool_use_id)
                if owner is not None and owner != agent_id:
                    continue
                timed.append((spawn.ts, spawn.tool_use_id, spawn))
        timed.sort(key=lambda item: (item[0], item[1]))
        candidates = [item[2] for item in timed]
        if len(candidates) == 1:
            only = candidates[0]
            return Link(
                "inferred",
                parent=only.caller,
                spawn=only.tool_use_id,
                evidence=_evidence(only.event_id, agent.start_event),
            )
        return Link(
            "ambiguous",
            candidates=tuple(c.tool_use_id for c in candidates),
            evidence=_evidence(*(c.event_id for c in candidates), agent.start_event),
        )

    def _reevaluate(self, session_id: str, state: SessionState) -> list[Row]:
        """Re-run inference for sub-agents still unlinked or ambiguous."""
        emitted: list[Row] = []
        for agent_id, agent in state.agents.items():
            if not agent.start_event:
                continue
            if agent.link is not None and agent.link.method != "ambiguous":
                continue
            emitted.extend(
                self._offer(
                    session_id, state, agent_id, self._infer(state, agent_id, agent)
                )
            )
        return emitted

    # ----------------------------------------------------- trace / transcript

    def offer_link(self, session_id: str, agent_id: str, link: Link) -> list[Row]:
        """Offer a trace or transcript link; return rows when it upgrades the link."""
        if not session_id or not agent_id:
            return []
        state = self._session(session_id)
        state.agents.setdefault(agent_id, AgentState())
        return self._offer(session_id, state, agent_id, link)

    def ensure_agent(
        self, session_id: str, agent_id: str, evidence: tuple[str, ...] = ()
    ) -> list[Row]:
        """Give a sub-agent seen by any source a row; return it when it is new.

        Until a source answers, the link is ``ambiguous`` with no candidate and
        no parent, never a guessed one; a stronger source upgrades it later.
        A sub-agent that already has a link gets nothing new.
        """
        if not session_id or not agent_id:
            return []
        state = self._session(session_id)
        agent = state.agents.setdefault(agent_id, AgentState())
        if agent.link is not None:
            return []
        unknown = Link("ambiguous", evidence=_evidence(*evidence))
        return self._offer(session_id, state, agent_id, unknown)

    # ------------------------------------------------------------- internals

    def _offer(
        self, session_id: str, state: SessionState, agent_id: str, link: Link
    ) -> list[Row]:
        """Apply a link when it is stronger (or equal and different)."""
        agent = state.agents[agent_id]
        current = agent.link
        if current is not None:
            if link.rank < current.rank or link == current:
                return []
            if link.rank == current.rank and not _adds_information(link, current):
                return []
        agent.link = link
        if link.spawn:
            state.claimed[link.spawn] = agent_id
        return [self._row(session_id, agent_id, agent)]

    @staticmethod
    def _row(session_id: str, agent_id: str, agent: AgentState) -> Row:
        """Return the ``agent_links`` row of a sub-agent's current link."""
        link = agent.link
        if link is None:
            raise ValueError("no link to write")
        return {
            "session_id": session_id,
            "agent_id": agent_id,
            "agent_type": agent.agent_type,
            "parent_agent_id": link.parent,
            "spawn_tool_use_id": link.spawn,
            "candidate_tool_use_ids": list(link.candidates),
            "link_method": link.method,
            "link_rank": link.rank,
            "spawned_at": agent.spawned_at,
            "evidence_event_ids": list(link.evidence),
            "ingested_at": None,
        }


def _evidence(*event_ids: str) -> tuple[str, ...]:
    """Return the non-empty evidence ids in order, without repeats."""
    seen: dict[str, None] = {}
    for event_id in event_ids:
        if event_id:
            seen.setdefault(event_id, None)
    return tuple(seen)


def _adds_information(new: Link, old: Link) -> bool:
    """Return True when an equal-rank link carries more than the current one."""
    if new.method == "ambiguous":
        return len(new.candidates) > len(old.candidates)
    return bool(new.spawn and not old.spawn) or set(new.evidence) > set(old.evidence)


def lineage_batch(links: list[Row]) -> Batch:
    """Return the ``agent_links`` batch for lineage updates."""
    token = batch_token(
        "agent_links",
        *(
            compact_json(
                [
                    row["session_id"],
                    row["agent_id"],
                    row["link_method"],
                    row["parent_agent_id"],
                    row["spawn_tool_use_id"],
                    row["candidate_tool_use_ids"],
                    row["agent_type"],
                    str(row["spawned_at"]),
                    row["evidence_event_ids"],
                ]
            )
            for row in links
        ),
    )
    return Batch(table="agent_links", rows=links, token=token, dedupe=False)
