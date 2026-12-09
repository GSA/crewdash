"""The end-to-end canary and the ingest heartbeat readings (``pipeline_health``).

Every ``ingest.canary_seconds`` ingest queues one synthetic canary reading:
component ``canary``, check ``e2e``, ``observed_at`` the time it was written.
It travels through the same buffered writer as real rows, and when it is
stored its ``value`` becomes the store lag in seconds (``ingested_at`` minus
``observed_at``); the API adds the screen lag when it displays it.
The canary lives only in ``pipeline_health`` and carries ``"canary": true`` in
its detail, so it is never counted as agent or workflow activity.
"""

from __future__ import annotations

import shutil
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from crewdash.ingest.common import compact_json
from crewdash.ingest.sink import Batch, Row, batch_token

TABLE: Final[str] = "pipeline_health"
CANARY_COMPONENT: Final[str] = "canary"
CANARY_CHECK: Final[str] = "e2e"
HEARTBEAT_CHECK: Final[str] = "heartbeat"
DISK_COMPONENT: Final[str] = "ingest"
DISK_CHECK: Final[str] = "disk_free"
"""The data home's free disk, read with the heartbeat (the Health page's tile)."""
DISK_WARN_BYTES: Final[int] = 2 * 1024**3
"""Below this much free disk the reading is ``warn`` (the doctor's threshold)."""


def _set_store_lag(row: Row, stored_at: datetime) -> None:
    """Set a canary's value to its store lag when it is stored."""
    observed = row["observed_at"]
    row["value"] = max((stored_at - observed).total_seconds(), 0.0)


def canary_batch(sequence: int, written_at: datetime) -> Batch:
    """Return the batch holding one canary reading."""
    row: Row = {
        "component": CANARY_COMPONENT,
        "check_name": CANARY_CHECK,
        "status": "ok",
        "value": None,
        "unit": "seconds",
        "detail": compact_json(
            {"canary": True, "sequence": sequence, "writer": "ingest"}
        ),
        "observed_at": written_at,
        "ingested_at": None,
    }
    return Batch(
        table=TABLE,
        rows=[row],
        token=batch_token(TABLE, CANARY_COMPONENT, written_at.isoformat(), sequence),
        prepare=_set_store_lag,
        dedupe=False,
    )


def disk_batch(data_home: Path, observed_at: datetime) -> Batch | None:
    """Return the reading of the free disk under ``data_home``, or None when the
    path cannot be measured (the heartbeat still goes out)."""
    try:
        usage = shutil.disk_usage(data_home)
    except OSError:
        return None
    row: Row = {
        "component": DISK_COMPONENT,
        "check_name": DISK_CHECK,
        "status": "warn" if usage.free < DISK_WARN_BYTES else "ok",
        "value": float(usage.free),
        "unit": "bytes",
        "detail": compact_json({"path": str(data_home), "total_bytes": usage.total}),
        "observed_at": observed_at,
        "ingested_at": None,
    }
    return Batch(
        table=TABLE,
        rows=[row],
        token=batch_token(TABLE, DISK_CHECK, observed_at.isoformat()),
        dedupe=False,
    )


def heartbeat_batch(
    readings: Mapping[str, Mapping[str, Any]], observed_at: datetime
) -> Batch:
    """Return one heartbeat reading per source: rows read since the last one."""
    rows: list[Row] = []
    for component, counts in sorted(readings.items()):
        failed = bool(counts.get("errors")) or not counts.get("store_available", True)
        rows.append(
            {
                "component": component,
                "check_name": HEARTBEAT_CHECK,
                "status": "error" if failed else "ok",
                "value": float(counts.get("rows", 0)),
                "unit": "rows",
                "detail": compact_json(dict(sorted(counts.items()))),
                "observed_at": observed_at,
                "ingested_at": None,
            }
        )
    return Batch(
        table=TABLE,
        rows=rows,
        token=batch_token(TABLE, HEARTBEAT_CHECK, observed_at.isoformat()),
        dedupe=False,
    )
