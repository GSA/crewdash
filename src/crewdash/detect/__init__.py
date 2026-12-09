"""The detect service: Tiers 1-3 over the store (``crewdash-svc detect``).

``register(subparsers)`` adds the ``detect`` entry point listed in
``contracts/cli.yaml``. Everything else is imported lazily so the package
imports with the standard library alone.
"""

from __future__ import annotations

import argparse
import logging
import signal
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # type names only; the package itself imports nothing else
    from crewdash.detect.engine import Engine

__all__ = ["register", "main"]


def register(subparsers: Any) -> None:
    """Add ``detect`` to the ``crewdash-svc`` parser."""
    parser = subparsers.add_parser(
        "detect",
        help="Run Tier 1 per ingest batch and Tiers 2-3 on schedule; write detections.",
    )
    parser.add_argument(
        "--rules-dir",
        type=Path,
        default=None,
        help="Directory of DET-nn.yaml rules (default: detections/).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="crewdash.yaml (default: the data home's copy).",
    )
    parser.add_argument(
        "--poll-seconds",
        type=float,
        default=2.0,
        help="Seconds between scheduler ticks.",
    )
    parser.add_argument(
        "--once", action="store_true", help="Run each tier once and exit."
    )
    parser.set_defaults(func=main)


def _build_engine(args: argparse.Namespace) -> Engine:
    """Load settings and rules and return an Engine over the ClickHouse store."""
    # pylint: disable=import-outside-toplevel
    from crewdash.config import load_settings
    from crewdash.detect import engine as detect_engine
    from crewdash.detect.budget import AlertBudget
    from crewdash.detect.model import ContentFlags
    from crewdash.detect.rules import load_rules
    from crewdash.detect.store import ClickHouseStore, connect

    settings = load_settings(getattr(args, "config", None))
    rules = load_rules(getattr(args, "rules_dir", None))
    store = ClickHouseStore(
        connect(settings),
        ContentFlags(
            hooks=settings.content.hooks,
            transcripts=settings.content.transcripts,
            otel=settings.content.otel,
        ),
    )
    budget = AlertBudget(
        max_pushed_per_day=settings.alerts.max_pushed_per_day,
        medium_pushed_per_day=settings.alerts.medium_pushed_per_day,
    )
    return detect_engine.Engine(
        store=store, rules=rules, writer=detect_engine.RowWriter(budget=budget)
    )


def main(args: argparse.Namespace) -> int:
    """Run the detect service until SIGTERM or SIGINT."""
    logging.basicConfig(level=logging.INFO)
    engine = _build_engine(args)
    if getattr(args, "once", False):
        engine.start()
        for tier in (1, 2, 3):
            engine.run_tier(tier)
        return 0
    stopping = {"flag": False}

    def stop(_signum: int, _frame: object) -> None:
        stopping["flag"] = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    engine.run_forever(
        float(getattr(args, "poll_seconds", 2.0)), should_stop=lambda: stopping["flag"]
    )
    return 0
