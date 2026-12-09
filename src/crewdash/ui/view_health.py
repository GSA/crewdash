"""Health page: pipeline health, canary lag, and the services graph.

One live fragment re-queried every two seconds shows the overall status (a
badge), the end-to-end canary lag against its target, validation failures,
the collector queue, free disk, the last audit seal, every health check with
its detail as words, and the Compose services graph from the ``Graphs``
Protocol with its table twin.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING

import streamlit as st

from crewdash.ui.backend import Backend
from crewdash.ui.text import (
    DASH,
    as_number,
    flatten,
    fmt_bytes,
    fmt_duration,
    fmt_group,
    fmt_time,
    fmt_time_short,
    md_escape,
    status_label,
)
from crewdash.ui.widgets import (
    LIVE_SECONDS,
    definitions_popover,
    heading,
    metric,
    require_backend,
    safe,
    show_graph,
    status_tile,
    table,
)

if TYPE_CHECKING:
    from contracts.interfaces import CanaryLag, PipelineHealth


def render() -> None:
    """Draw the Health page."""
    st.title("Health")
    backend = require_backend()
    live_health(backend)


def canary_tiles(canary: CanaryLag) -> list[tuple[str, str]]:
    """Return the canary tiles; a lag over target is marked in words."""
    p95 = as_number(canary["p95_screen_lag_seconds_30m"])
    target = as_number(canary["target_seconds"])
    p95_text = fmt_duration(p95)
    if p95 is not None and target is not None:
        p95_text += " ▲ over target" if p95 > target else " ● within target"
    return [
        ("Store lag", fmt_duration(canary["store_lag_seconds"])),
        ("Screen lag", fmt_duration(canary["screen_lag_seconds"])),
        ("Screen lag p95, 30 min", p95_text),
        ("Target", fmt_duration(target)),
        ("Canary written", fmt_time(canary["last_written_at"])),
        ("Canary stored", fmt_time(canary["last_stored_at"])),
    ]


def pipeline_tiles(health: PipelineHealth) -> list[tuple[str, str]]:
    """Return the pipeline tiles after the status badge.

    The collector queue (``collector_queue_size``) has no writer in this
    release and is not shown; the API still carries it as null.
    """
    return [
        ("Validation failures, 24 h", fmt_group(health["validation_failures_24h"])),
        ("Disk free", fmt_bytes(health["disk_free_bytes"])),
        ("Last audit seal", fmt_time_short(health["last_audit_seal_at"])),
    ]


def detail_text(detail: Mapping[str, object]) -> str:
    """Return a check's detail mapping as "key: value · key: value" words."""
    parts = []
    for key, value in detail.items():
        if isinstance(value, (Mapping, list, tuple)):
            shown = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
        elif value is None or value == "":
            shown = DASH
        else:
            shown = str(value)
        parts.append(f"{flatten(key)}: {flatten(shown)}")
    return " · ".join(parts) or DASH


@st.fragment(run_every=LIVE_SECONDS)
def live_health(backend: Backend) -> None:
    """The live part of the page."""
    health = safe("Pipeline health", backend.queries.pipeline_health)
    if health is None:
        return
    st.caption(
        md_escape(
            f"As of {fmt_time(health['generated_at'])}; refreshes every "
            f"{LIVE_SECONDS} s."
        )
    )
    with st.container(border=True):
        heading("Pipeline", tip="The pipeline's state from its newest readings.")
        tiles = pipeline_tiles(health)
        columns = st.columns(3)
        status_tile(columns[0], "Status", health["status"])
        for index, (label, value) in enumerate(tiles, start=1):
            metric(columns[index % 3], label, value)
        definitions_popover(["Status", *(label for label, _value in tiles)])
    with st.container(border=True):
        heading(
            "Canary lag",
            tip="How long an event takes to reach the store and this screen.",
        )
        tiles = canary_tiles(health["canary"])
        columns = st.columns(3)
        for index, (label, value) in enumerate(tiles):
            metric(columns[index % 3], label, value)
        definitions_popover([label for label, _value in tiles])
    with st.container(border=True):
        heading("Checks", tip="The newest reading of every health check.")
        table(
            [
                {
                    "component": check["component"],
                    "check": check["check_name"],
                    "status": status_label(check["status"]),
                    "value": check["value"],
                    "unit": check["unit"],
                    "detail": detail_text(check["detail"]),
                    "observed": fmt_time(check["observed_at"]),
                }
                for check in health["checks"]
            ],
            [
                ("component", "Component"),
                ("check", "Check"),
                ("status", "Status"),
                ("value", "Value"),
                ("unit", "Unit"),
                ("detail", "Detail"),
                ("observed", "Observed"),
            ],
        )
    graphs = backend.graphs
    show_graph(
        "The services graph",
        lambda: graphs.services_graph(health),
        graphs,
        "services",
    )
