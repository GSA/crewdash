"""Design defaults shared by the ingest command modules.

``crewdash.ingest.backfill`` registers the ``admin backfill`` task cheaply and
imports ``crewdash.ingest.cli`` only when the task runs; both read their shared
default here, so the command handlers never import the registration module.
"""

from __future__ import annotations

from typing import Final

DEFAULT_BACKFILL_TIMEOUT_SECONDS: Final[float] = 3600.0
"""Design default: how long the task waits for the store to take every row."""
