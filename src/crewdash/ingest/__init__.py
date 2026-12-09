"""The ``ingest`` service: file sources into the store (``crewdash-svc ingest``).

It polls run ledgers (``runs/*/*/events.jsonl``), run records
(``runs/*/*/data/run.json``), the hook spool, the OTLP spool (trace lineage
only), and Claude Code transcript metadata; it writes ``ledger_events``,
``run_records``, ``hook_events``, ``transcript_meta``, ``agent_links``, and the
canary and heartbeat readings in ``pipeline_health``. The heavy modules are
imported only when the command runs, so ``crewdash.svc`` can register every
entry point cheaply.
"""

from __future__ import annotations

import argparse
from typing import Any


def _run(args: argparse.Namespace) -> int:
    """Run the ingest service."""
    from crewdash.ingest.cli import (  # pylint: disable=import-outside-toplevel
        run_ingest,
    )

    return run_ingest(args)


def register(subparsers: Any) -> None:
    """Add the ``ingest`` entry point to ``crewdash-svc``."""
    parser = subparsers.add_parser(
        "ingest",
        help="poll ledgers, run records, the hook spool, and transcripts",
        description=(
            "Poll ledgers, run records, the hook spool, and transcripts; "
            "write the store."
        ),
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="run one polling pass, store it, and exit",
    )
    parser.set_defaults(func=_run)
