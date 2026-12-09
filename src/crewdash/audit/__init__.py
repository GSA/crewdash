"""The crew-dash audit archive: the sealer service and the offline verifier.

``register(subparsers)`` adds ``crewdash-svc sealer`` (``contracts/cli.yaml``):
a long-running loop that

* seals the spool into daily hash-chained segments with Ed25519-signed
  checkpoints (``audit.seal``) and records each seal in ``pipeline_health``
  (component ``sealer``, check ``seal``) for the API's "last audit seal";
* about once a minute runs the scheduled backups that are due
  (``store.schedule``): the weekly store backup and the daily archive copy
  into ``<data home>/backups``, pruned to ``retention.backups_keep``, each
  run recorded in ``pipeline_health`` (component ``backup``);
* every few minutes asks the store to (re)install the rollup views, so the
  OTel parts appear once the collector has created its tables, recomputing
  every rollup period once when a view changed (``store.rollup.sync_rollups``).

The store being down, or a backup failing, never stops the sealing; it is
logged and retried. ``--once`` seals one cycle and exits without backups.

``crewdash.audit.verify`` is the ``audit-verify`` admin task.
"""

from __future__ import annotations

import argparse
import json
import logging
import time
from datetime import UTC, datetime
from typing import Any, Final

from crewdash.common.columns import PIPELINE_HEALTH_COLUMNS
from crewdash.config import Settings

LOG = logging.getLogger(__name__)

DEFAULT_INTERVAL_SECONDS: Final[float] = 10.0
MAINTENANCE_SECONDS: Final[float] = 300.0
BACKUP_CHECK_SECONDS: Final[float] = 60.0
SEAL_RECORD_SECONDS: Final[float] = 60.0
"""An idle seal cycle (no records) is recorded at most this often."""


class StoreTasks:
    """The sealer's store-side chores, sharing one lazily opened writer client."""

    def __init__(self, settings: Settings) -> None:
        """Bind the chores to ``settings``; nothing connects yet."""
        self.settings = settings
        self._client: Any = None
        self._seal_recorded_at: datetime | None = None

    def client(self) -> Any:
        """Return the writer client, connecting on first use."""
        if self._client is None:
            # pylint: disable-next=import-outside-toplevel
            from crewdash.store import client as store_client

            target = store_client.target_from_settings(self.settings, "writer")
            self._client = store_client.connect(target)
        return self._client

    def reset(self) -> None:
        """Drop the client after a failure so the next call reconnects."""
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # pylint: disable=broad-exception-caught
                LOG.debug("closing the store client failed", exc_info=True)
        self._client = None

    def record_seal(self, result: Any) -> None:
        """Write one pipeline_health reading for a seal cycle (best effort).

        A cycle that sealed nothing is recorded at most once a minute: the
        sealer runs every ten seconds, and its idle readings were a third of
        every health row written (2026-10-17).
        """
        now = datetime.now(UTC)
        if not result.records and self._seal_recorded_at is not None:
            if (now - self._seal_recorded_at).total_seconds() < SEAL_RECORD_SECONDS:
                return
        self._seal_recorded_at = now
        detail = json.dumps(
            {"day": result.day.isoformat(), "last_seq": result.last_seq},
            sort_keys=True,
        )
        row = ["sealer", "seal", "ok", float(result.records), "records", detail]
        try:
            self.client().insert(
                "pipeline_health",
                [[*row, now, now]],
                column_names=list(PIPELINE_HEALTH_COLUMNS),
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            LOG.warning("could not record the seal in pipeline_health: %s", exc)
            self.reset()

    def maintain(self) -> None:
        """Install or upgrade the rollup views, rebuilding once on a change."""
        # pylint: disable-next=import-outside-toplevel
        from crewdash.store import rollup

        try:
            rollup.sync_rollups(self.client(), self.settings.store.database)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            LOG.warning("rollup view maintenance failed: %s", exc)
            self.reset()

    def _open_store(self) -> tuple[Any, str]:
        """Return the writer client and the database a backup reads."""
        return self.client(), self.settings.store.database

    def _record_backup(self, outcome: Any) -> None:
        """Insert one backup run into pipeline_health; reconnect after a failure."""
        # pylint: disable-next=import-outside-toplevel
        from crewdash.store.schedule import insert_health

        try:
            insert_health(self.client(), outcome)
        except Exception:
            self.reset()
            raise

    def run_backups(self, now: datetime | None = None) -> None:
        """Run the scheduled backups that are due; never raise."""
        # pylint: disable-next=import-outside-toplevel
        from crewdash.store.schedule import BackupPlan, run_due

        home = self.settings.data_home
        plan = BackupPlan(
            backups_dir=home / "backups",
            audit_dir=home / "audit",
            keep=self.settings.retention.backups_keep,
        )
        try:
            outcomes = run_due(
                now or datetime.now(UTC),
                plan,
                store=self._open_store,
                record=self._record_backup,
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            LOG.error("scheduled backups failed: %s", exc)
            self.reset()
            return
        for outcome in outcomes:
            if outcome.status != "ok":
                self.reset()
            LOG.info("backup %s: %s", outcome.task, outcome.status)


def _run_sealer(args: argparse.Namespace) -> int:
    """Handle ``crewdash-svc sealer``."""
    # pylint: disable=import-outside-toplevel
    from crewdash.audit.chain import AuditError
    from crewdash.audit.seal import Sealer
    from crewdash.config import load_settings

    settings = load_settings()
    sealer = Sealer(settings.data_home)
    tasks = StoreTasks(settings)
    last_maintenance = 0.0
    last_backup_check = 0.0
    while True:
        try:
            result = sealer.seal_once()
            if result.records or result.closed_days:
                LOG.info("sealed %d records into %s", result.records, result.day)
            tasks.record_seal(result)
        except (AuditError, OSError) as exc:
            LOG.error("sealing failed: %s", exc)
            if args.once:
                return 1
        if args.once:
            return 0
        if time.monotonic() - last_backup_check >= BACKUP_CHECK_SECONDS:
            tasks.run_backups()
            last_backup_check = time.monotonic()
        if time.monotonic() - last_maintenance >= MAINTENANCE_SECONDS:
            tasks.maintain()
            last_maintenance = time.monotonic()
        time.sleep(args.interval)


def register(subparsers: Any) -> None:
    """Add ``crewdash-svc sealer`` to the service parser."""
    choices = getattr(subparsers, "choices", None) or {}
    if "sealer" in choices:
        return
    parser = subparsers.add_parser(
        "sealer",
        help="Seal spool files into daily hash-chained NDJSON segments with signed "
        "checkpoints, and run the scheduled backups.",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL_SECONDS,
        help="seconds between seal cycles",
    )
    parser.add_argument("--once", action="store_true", help="seal one cycle and exit")
    parser.set_defaults(func=_run_sealer)
