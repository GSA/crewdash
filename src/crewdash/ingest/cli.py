"""Command handlers: ``crewdash-svc ingest`` and ``crewdash-svc admin backfill``.

Both return a process exit code: 0 on success, 1 on any failure (the message
says what failed), matching the ``crewdash-svc`` contract in
``contracts/cli.yaml``.
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from collections.abc import Callable
from types import FrameType
from typing import Final

from crewdash.config import ConfigError, Settings, load_settings
from crewdash.ingest.defaults import DEFAULT_BACKFILL_TIMEOUT_SECONDS
from crewdash.ingest.service import IngestService
from crewdash.ingest.sink import ClickHouseStore, Store
from crewdash.ingest.watermark import FileWatermarks, MemoryWatermarks

LOG = logging.getLogger(__name__)

WATERMARKS_DIR: Final[str] = "watermarks"


def build_store(settings: Settings) -> Store:
    """Return the ClickHouse store for the writer user."""
    return ClickHouseStore.from_settings(settings.store)


STORE_FACTORY: list[Callable[[Settings], Store]] = [build_store]
"""The store factory in use (a one-item list so tests can swap it)."""


def _configure_logging() -> None:
    """Log to stderr at INFO unless the entry point configured logging already."""
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )


def _settings(args: argparse.Namespace) -> Settings:
    """Return settings passed by the entry point, or load them."""
    given = getattr(args, "settings", None)
    if isinstance(given, Settings):
        return given
    return load_settings()


def run_ingest(args: argparse.Namespace) -> int:
    """Run the ingest service until SIGTERM or SIGINT (or one pass with --once)."""
    _configure_logging()
    try:
        settings = _settings(args)
    except ConfigError as exc:
        LOG.error("invalid configuration: %s", exc)
        return 1
    service = IngestService(
        settings,
        STORE_FACTORY[0](settings),
        FileWatermarks(settings.data_home / WATERMARKS_DIR),
    )
    if getattr(args, "once", False):
        service.discover()
        service.poll_all()
        service.write_canary()
        if not service.writer.flush():
            LOG.error(
                "store unavailable: %d rows not stored", service.writer.pending_rows
            )
            return 1
        return 0
    stop = threading.Event()

    def _stop(signum: int, _frame: FrameType | None) -> None:
        LOG.info("signal %d received; stopping", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    service.run(stop)
    return 0


def run_backfill(args: argparse.Namespace) -> int:
    """Re-ingest every configured source from the start (idempotent)."""
    _configure_logging()
    try:
        settings = _settings(args)
    except ConfigError as exc:
        LOG.error("invalid configuration: %s", exc)
        return 1
    timeout = float(getattr(args, "timeout_seconds", DEFAULT_BACKFILL_TIMEOUT_SECONDS))
    service = IngestService(settings, STORE_FACTORY[0](settings), MemoryWatermarks())
    completed = service.drain(timeout)
    written = service.writer.rows_written
    skipped = service.writer.rows_skipped
    for table in sorted(set(written) | set(skipped)):
        sys.stdout.write(
            f"backfill {table}: {written.get(table, 0)} stored, "
            f"{skipped.get(table, 0)} already present\n"
        )
    if not completed:
        LOG.error(
            "backfill incomplete after %.0f s: %d rows not stored (store unavailable?)",
            timeout,
            service.writer.pending_rows,
        )
        return 1
    return 0
