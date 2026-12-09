"""The one gate-wait pairing rule (``runs_index.gate_wait_seconds``).

``contracts/fields.csv`` and ``contracts/api.openapi.yaml`` state it; gate lines
pair in line order:

* a ``gate_resolved`` closes the open ``gate_requested`` with the same
  ``detail.gate`` label, latest open first, in any step;
* an unlabeled ``gate_resolved`` closes the latest open unlabeled request of its
  own step;
* a resolve with nothing open is ignored, and unresolved requests add nothing;
* a wait is the resolved stamp minus the requested stamp (kept as it is when
  negative); a pair with an unknown stamp is closed but adds nothing;
* a step's gate wait is the sum of the waits whose ``gate_requested`` is in that
  step (``agg_hourly`` counts each wait in the hour of its ``gate_resolved``).

This is the rule of the ledger writer (``open_gates`` and ``_gate_label``), with the unlabeled case scoped to the step as
the contract states. ``crewdash.store.rollup`` holds its SQL twin. A label is the
``detail.gate`` text; a non-string label is its compact JSON text.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

GATE_REQUESTED: Final[str] = "gate_requested"
GATE_RESOLVED: Final[str] = "gate_resolved"
GATE_EVENTS: Final[frozenset[str]] = frozenset({GATE_REQUESTED, GATE_RESOLVED})


@dataclass(frozen=True)
class GateLine:
    """One gate ledger line as the pairing reads it.

    ``ref`` is the caller's id of the line (``event_id``), carried through as is.
    """

    event: str
    step: str
    label: str | None
    ts: datetime | None
    ref: str = ""


@dataclass(frozen=True)
class GateWait:
    """One ``gate_requested`` and the ``gate_resolved`` that closed it (or None)."""

    request: GateLine
    resolve: GateLine | None = None

    @property
    def step(self) -> str:
        """The step of the request, which the wait counts toward."""
        return self.request.step

    @property
    def closed(self) -> bool:
        """True once a ``gate_resolved`` closed the request."""
        return self.resolve is not None

    @property
    def seconds(self) -> float | None:
        """Resolved minus requested; None while open or when a stamp is unknown."""
        if self.resolve is None or self.resolve.ts is None or self.request.ts is None:
            return None
        return (self.resolve.ts - self.request.ts).total_seconds()


def _json_object(detail: object) -> Mapping[str, Any] | None:
    """Return a ledger ``detail`` (a dict or its JSON text) as a mapping, or None."""
    if isinstance(detail, Mapping):
        return detail
    if not isinstance(detail, str) or not detail:
        return None
    try:
        parsed = json.loads(detail)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def gate_label(detail: object) -> str | None:
    """Return the pairing label of a line's ``detail`` (dict or JSON text), or None.

    A missing or null ``detail.gate`` is unlabeled; a string is its own label; any
    other JSON value is labeled by its compact JSON text.
    """
    obj = _json_object(detail)
    if obj is None:
        return None
    value = obj.get("gate")
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _utc(value: object) -> datetime | None:
    """Return a datetime as aware UTC (naive means UTC); anything else is None."""
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _line_order(row: Mapping[str, Any]) -> tuple[int, str]:
    """Return the sort key of a stored ledger row: line number, then event id."""
    line_no = row.get("line_no")
    if isinstance(line_no, bool) or not isinstance(line_no, int):
        line_no = 0
    return (line_no, str(row.get("event_id", "")))


def ledger_gate_lines(rows: Iterable[Mapping[str, Any]]) -> list[GateLine]:
    """Return the gate lines of stored ``ledger_events`` rows, in line order.

    Each row holds ``event``, ``step``, ``detail``, ``ts_parsed`` and, for the
    order, ``line_no`` and ``event_id`` (ties on ``line_no`` break on
    ``event_id``, as the SQL twin orders them).
    """
    gates = [row for row in rows if row.get("event") in GATE_EVENTS]
    gates.sort(key=_line_order)
    return [
        GateLine(
            event=str(row["event"]),
            step=str(row.get("step") or ""),
            label=gate_label(row.get("detail")),
            ts=_utc(row.get("ts_parsed")),
            ref=str(row.get("event_id", "")),
        )
        for row in gates
    ]


def _key(line: GateLine) -> tuple[bool, str]:
    """Return the pairing key: the label in any step, or the step when unlabeled."""
    if line.label is None:
        return (False, line.step)
    return (True, line.label)


def pair_gates(lines: Iterable[GateLine]) -> list[GateWait]:
    """Pair gate lines given in line order; return every request, in request order.

    A closed request carries the ``gate_resolved`` that closed it; an open one
    carries None.
    """
    requests: list[GateLine] = []
    resolves: dict[int, GateLine] = {}
    open_stacks: dict[tuple[bool, str], list[int]] = {}
    for line in lines:
        if line.event == GATE_REQUESTED:
            open_stacks.setdefault(_key(line), []).append(len(requests))
            requests.append(line)
        elif line.event == GATE_RESOLVED:
            stack = open_stacks.get(_key(line))
            if stack:
                resolves[stack.pop()] = line
    return [
        GateWait(request, resolves.get(index)) for index, request in enumerate(requests)
    ]


def total_wait(waits: Iterable[GateWait]) -> float:
    """Return the summed seconds of the closed waits with two known stamps."""
    total = 0.0
    for wait in waits:
        seconds = wait.seconds
        if seconds is not None:
            total += seconds
    return total


def step_waits(waits: Iterable[GateWait]) -> dict[str, float]:
    """Return the summed closed wait per step of the request."""
    totals: dict[str, float] = {}
    for wait in waits:
        seconds = wait.seconds
        if seconds is not None:
            totals[wait.step] = totals.get(wait.step, 0.0) + seconds
    return totals


def open_requests(waits: Iterable[GateWait]) -> list[GateLine]:
    """Return the requests no ``gate_resolved`` closed, in request order."""
    return [wait.request for wait in waits if not wait.closed]
