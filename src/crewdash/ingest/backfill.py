"""``crewdash-svc admin backfill``: re-ingest every configured source from the start.

The task reads every ledger, run record, spool file, and transcript from byte 0
with in-memory watermarks, so it never moves the live service's watermarks, and
skips every ``event_id`` already stored: a second backfill adds no rows.
"""

from __future__ import annotations

import argparse
from typing import Any

from crewdash.ingest.defaults import DEFAULT_BACKFILL_TIMEOUT_SECONDS

__all__ = ["DEFAULT_BACKFILL_TIMEOUT_SECONDS", "register"]


def _run(args: argparse.Namespace) -> int:
    """Run the backfill task."""
    from crewdash.ingest.cli import (  # pylint: disable=import-outside-toplevel
        run_backfill,
    )

    return run_backfill(args)


def register(subparsers: Any) -> None:
    """Add the ``backfill`` task to the ``admin`` sub-command parser."""
    parser = subparsers.add_parser(
        "backfill",
        help="re-ingest every configured source from the start (idempotent)",
        description=__doc__,
    )
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=DEFAULT_BACKFILL_TIMEOUT_SECONDS,
        help="give up (exit 1) when the store has not taken every row by then",
    )
    parser.set_defaults(func=_run)
