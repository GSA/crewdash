"""What every stat tile and table column of the dashboard means, in one place.

``DEFINITIONS`` maps a label exactly as it is shown (a tile label or a column
header) to one or two sentences a reader can act on: where the number comes
from, what it counts, and what it leaves out. ``metric`` and ``table`` in
``crewdash.ui.widgets`` look the label up and pass the text as the element's
``help``, so a definition is written once and shown wherever the label appears.
The derivations follow the ``x-crewdash-derived`` notes of
``contracts/api.openapi.yaml``; a test checks that every label the pages show
has an entry.

Times are UTC throughout; a definition says so where a tile shows a time.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Final, Mapping

TILE_DEFINITIONS: Final[Mapping[str, str]] = MappingProxyType(
    {
        # Overview: now
        "Workflows running": "Workflows with at least one run in progress.",
        "Runs running": "Runs whose status is running (from the run index).",
        "Sessions active": (
            "Claude Code sessions in state active: an event within the idle "
            "window and no SessionEnd yet."
        ),
        "Agents active": (
            "Sub-agents started and not yet stopped, summed over the active "
            "sessions (SubagentStart minus SubagentStop hook events)."
        ),
        # Overview: today (UTC day) and the statistics window
        "Runs started today": "Runs whose start falls in the current UTC day.",
        "Steps done today": "step_end ledger lines written in the current UTC day.",
        "Agents launched today": (
            "SubagentStart hook events in the current UTC day, from the hourly "
            "rollup of the sessions linked to a run."
        ),
        "Tool calls today": (
            "PreToolUse hook events in the current UTC day; sessions without "
            "hooks add nothing."
        ),
        "Errors today": "Error-level ledger lines written in the current UTC day.",
        "Retries today": "Retry ledger events in the current UTC day.",
        "Tokens today": (
            "Input (cache reads and writes included) plus output tokens of the "
            "current UTC day, from the hourly rollup."
        ),
        "Cost today": (
            "Cost in US dollars of the current UTC day, from Claude Code's "
            "telemetry; sessions without telemetry add nothing."
        ),
        "Runs": "Runs that started in the window.",
        "Steps done": "step_end ledger lines written in the window.",
        "Agents launched / cap": (
            "Sub-agents launched over the agent cap. On the statistics card: "
            "SubagentStart hook events in the window over the summed caps of the "
            "runs started in it (no cap counts 0). On a run or step: the run "
            "record's own figures."
        ),
        "Tool calls": (
            "PreToolUse hook events; a session without hooks shows 0 even when "
            "its transcript holds tool calls."
        ),
        "Errors": "Error-level ledger lines.",
        "Retries": "Retry ledger events.",
        "Gate wait": (
            "Time a human gate stayed open (gate_requested to gate_resolved); on "
            "the Efficiency card an open gate counts up to now."
        ),
        "Cost": (
            "Cost in US dollars from Claude Code's telemetry; sessions without "
            "telemetry add nothing."
        ),
        "Run p50": "Median duration of the runs that started and ended in the window.",
        "Run p95": (
            "95th percentile duration of the runs that started and ended in the "
            "window."
        ),
        "Step p50": (
            "Median duration of the steps that started and ended in the window."
        ),
        "Step p95": (
            "95th percentile duration of the steps that started and ended in the "
            "window."
        ),
        # Run page
        "Status": (
            "The run's status from its newest run record, else from the ledger "
            "(run_end or the last line)."
        ),
        "Steps done / total": (
            "Steps with a step_end ledger line over the steps the run declared."
        ),
        "Events": "Ledger lines of the run; a replayed line counts once.",
        "Last event": "Time of the newest event, UTC.",
        "Elapsed": "Time from the run's start to its end, or to now while it runs.",
        "Gates": (
            "Human gates approved over gates requested, with the number still "
            "pending, across every batch of the run."
        ),
        "Artifacts": "Files the run record lists as written by the run.",
        "Progress": "Steps complete over the steps the run declared.",
        "Needs attention": (
            "Steps the run record marks as blocked or failed, plus pending gates."
        ),
        "Wall time": "Time from the run's start to its end, or to now while it runs.",
        "Critical path": (
            "The longest chain of steps that had to run one after another, by "
            "their start and end stamps, clipped to the run's window."
        ),
        "Critical path share": (
            "Critical path over wall time; 100% means no parallel work."
        ),
        "Active time": (
            "Time at least one step or linked session was open, with gate waits "
            "removed."
        ),
        "Unattributed time": (
            "Wall time minus active time and gate wait: time nothing recorded "
            "was happening."
        ),
        "Retry amplification": (
            "Work attempts over distinct work items; 1.00x means nothing was "
            "retried."
        ),
        "Fan-out peak / cap": (
            "The most sub-agents open at one moment, over the run's agent cap."
        ),
        # Step page
        "Started": "Time of the step's first step_start line, UTC.",
        "Duration": (
            "First start to last end of the step; while it runs, the time since "
            "it started."
        ),
        # Session page
        "State": (
            "active: an event within the idle window; idle: none for longer; "
            "ended: a SessionEnd hook arrived."
        ),
        "Agents open / launched": (
            "Sub-agents started and not stopped, over the distinct sub-agents the "
            "session launched (hooks and transcript files)."
        ),
        "Tool failures": "PostToolUseFailure hook events.",
        "Permission denials": (
            "PermissionDenied hook events plus permission rejects in the telemetry."
        ),
        "Tokens": (
            "Input (cache reads and writes included) plus output tokens, from the "
            "transcripts, else from the telemetry."
        ),
        # Workflow page
        "Running": "Runs of this workflow in progress.",
        "Last run": "Status of the workflow's newest run.",
        "Last started": "Start time of the workflow's newest run, UTC.",
        # Health page
        "Validation failures, 24 h": (
            "Ledger lines of the last 24 hours that failed schema validation."
        ),
        "Disk free": (
            "Free space on the disk that holds the data home, read by ingest with "
            "every heartbeat; warn below 2 GiB."
        ),
        "Last audit seal": "Time the audit archive was last sealed, UTC.",
        "Store lag": (
            "Newest canary: time from its write to its arrival in the store."
        ),
        "Screen lag": (
            "Now minus the newest canary's write time, as measured by this page."
        ),
        "Screen lag p95, 30 min": (
            "95th percentile of the screen lag over the last 30 minutes of "
            "refreshes."
        ),
        "Target": "The event-to-screen target: 15 seconds.",
        "Canary written": "Time the newest canary row was written, UTC.",
        "Canary stored": "Time the newest canary row reached the store, UTC.",
    }
)
"""Stat tiles by label."""

COLUMN_DEFINITIONS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "Open": "Opens the item's page in a new tab.",
        "Run": "The run id; a run is keyed by project, workflow, and run id.",
        "Workflow": "The workflow's title, else its slug.",
        "Project": "The workspace-relative folder that holds the workflow's runs/.",
        "Category": "The workflow's category from its definition.",
        "Session": "The first eight characters of the Claude Code session id.",
        "Attribution": (
            "How the session was linked to a run: declared (crewdash run open "
            "inside the session), resource (launch attributes), cwd_window "
            "(working folder and time), or unattributed."
        ),
        "Main model": "The model the session's main agent used most recently.",
        "Agents launched": (
            "Distinct sub-agents the session launched (hooks and transcript files)."
        ),
        "Group": "The model, agent kind, or workflow the figures are summed over.",
        "Input tokens": "Input tokens, cache reads and writes included.",
        "Output tokens": "Output tokens.",
        "Cache read tokens": "Input tokens served from the prompt cache.",
        "Cache creation tokens": "Input tokens written to the prompt cache.",
        "Severity": "The finding's severity (high, medium, low, info).",
        "Detection": "The rule that raised the finding.",
        "Finding": "The finding's title.",
        "Last seen": "Time the finding was last raised, UTC.",
        "Count": "How many times the finding was raised.",
        "Acknowledged": "Whether an operator acknowledged the finding, and who.",
        "Push": (
            "What the alert budget decided: push (a desktop notification "
            "through crewdash notify), digest, or dashboard only."
        ),
        "Component": "The service and part that wrote the health reading.",
        "Check": "The name of the health check.",
        "Value": "The reading's value, in the unit shown.",
        "Unit": "The reading's unit.",
        "Detail": "The reading's details, as words.",
        "Observed": "Time the reading was taken, UTC.",
        "Sub-agent": "The sub-agent's id.",
        "Agent type": "The sub-agent's type as Claude Code reported it.",
        "Parent": "The agent that spawned the sub-agent, when known.",
        "Link method": (
            "The source that tied the sub-agent to its parent: trace, hook, "
            "transcript, inferred (timing), or ambiguous (not guessed)."
        ),
        "Edge in the graph": "How the link is drawn in the agent tree.",
        "Spawning tool call": "The parent's tool call that started the sub-agent.",
        "Candidate calls": (
            "Spawning calls that fell in the timing window when the link is ambiguous."
        ),
        "Spawned": "Time the sub-agent started, UTC.",
        "Ended": "Time the item ended, UTC.",
        "Tool": "The tool Claude Code called.",
        "Agent": "The agent that made the call: the main agent or a sub-agent id.",
        "Outcome": "success, failure, or denied, from the closing hook event.",
        "Input size": "Size of the tool input in bytes; content is never stored.",
        "Response size": "Size of the tool response in bytes; content is never stored.",
        "Flags": (
            "Screening flags on the call: instruction-shaped text in a result, "
            "or a sensitive path."
        ),
        "Step": "The step id.",
        "Name": "The step's name from the run record.",
        "Declared": "Whether the run record declares the step.",
        "Kind": (
            "What the timeline row is: a ledger node, a session, an agent, or a tool."
        ),
        "Item": "The row's label.",
        "Metric": "A metric the run record reports.",
        "Part": "A part of the run's wall time.",
        "Time": "The part's length.",
        "Point": "The x value of the point.",
    }
)
"""Table columns by header label; tile labels apply to columns of the same name."""


def define(label: str) -> str | None:
    """Return the definition of a tile label or a column header, or None."""
    return TILE_DEFINITIONS.get(label) or COLUMN_DEFINITIONS.get(label)
