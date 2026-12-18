"""The ingest service: poll every source, write batches, keep the canary going.

One loop serves every platform (file events do not cross Docker Desktop's VM
boundary reliably, so ingest polls): the hook spool every
``ingest.hooks_seconds``, ledgers every ``ledger_seconds``, run records every
``runrecord_seconds``, transcripts and the OTLP spool every
``transcripts_seconds``, discovery of new runs and transcripts every
``DISCOVERY_SECONDS``, and the canary plus heartbeat every ``canary_seconds``.
After each tick the buffered writer flushes; while the store is down it keeps
the queue and backs off, and sources stop reading once the queue is full. Once
the queue is empty, the derived ``sessions`` and ``runs_index`` rows of the keys
the stored batches touched are rebuilt every ``DERIVE_SECONDS``
(``crewdash.ingest.derived``).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Protocol, cast

from crewdash.config import Settings
from crewdash.ingest.canary import canary_batch, disk_batch, heartbeat_batch
from crewdash.ingest.claims import CLAIMS_DIR, UPLOADED_CLAIMS_DIR
from crewdash.ingest.common import SourceCounters, utc_now
from crewdash.ingest.derived import (
    DERIVE_SECONDS,
    DerivedTables,
    QueryStore,
    RefreshResult,
)
from crewdash.ingest.discovery import SPOOL_RUNS_DIR, UPLOADED_RUNS_DIR, discover_runs
from crewdash.ingest.hookspool import HookSpoolSource
from crewdash.ingest.ledger import LedgerSource, RunEndTracker
from crewdash.ingest.lineage import LineageResolver
from crewdash.ingest.lineage_seed import seed_lineage as replay_stored_hooks
from crewdash.ingest.otlp import OtlpTraceSource
from crewdash.ingest.runrecord import RunRecordSource, Validator
from crewdash.ingest.sink import (
    DEADLETTER_DIR,
    DEFAULT_MAX_PENDING_ROWS,
    Batch,
    BufferedWriter,
    Store,
    StoreError,
)
from crewdash.ingest.transcripts import TranscriptSource
from crewdash.ingest.watermark import Watermarks

LOG = logging.getLogger(__name__)

DISCOVERY_SECONDS: Final[float] = 10.0
"""Design default: how often new run folders and transcripts are looked for."""
IDLE_SLEEP_SECONDS: Final[float] = 0.25


class Source(Protocol):
    """A polled source."""

    counters: SourceCounters

    @property
    def name(self) -> str:
        """The source's short name (``ingest.<name>`` in heartbeats)."""

    def poll(self, has_capacity: Callable[[], bool] = ...) -> list[Batch]:
        """Return the batches read since the last poll."""


@dataclass
class TickReport:
    """What one tick did."""

    batches: int
    rows: int
    flushed: bool


class IngestService:  # pylint: disable=too-many-instance-attributes
    """Wire the sources, the lineage resolver, the canary, and the writer."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        settings: Settings,
        store: Store,
        watermarks: Watermarks,
        *,
        validator: Validator | None = None,
        max_pending_rows: int = DEFAULT_MAX_PENDING_ROWS,
        clock: Callable[[], datetime] = utc_now,
        monotonic: Callable[[], float] = time.monotonic,
        derive: bool | None = None,
        seed_lineage: bool | None = None,
    ) -> None:
        """Build every source from ``settings``.

        ``derive`` turns the ``sessions`` and ``runs_index`` rebuild on or off,
        and ``seed_lineage`` the replay of stored hook rows into the lineage
        resolver; by default both are on when the store answers read queries.
        """
        self.settings = settings
        self._clock = clock
        self._monotonic = monotonic
        ingest = settings.ingest
        self.writer = BufferedWriter(
            store,
            max_pending_rows=max_pending_rows,
            clock=clock,
            deadletter_dir=settings.data_home / "spool" / DEADLETTER_DIR,
        )
        queryable = callable(getattr(store, "query", None))
        self.derived: DerivedTables | None = None
        if derive or (derive is None and queryable):
            if not queryable:
                raise ValueError("deriving sessions and runs_index needs store.query")
            self.derived = DerivedTables(
                cast(QueryStore, store),
                clock=clock,
                claims_dir=settings.data_home.joinpath(*CLAIMS_DIR),
                uploaded_claims_dir=settings.data_home.joinpath(*UPLOADED_CLAIMS_DIR),
            )
            self.writer.listeners.append(self.derived.observe)
        self._next_derive = 0.0
        self.tracker = RunEndTracker()
        self.lineage = LineageResolver(
            ingest.lineage_window_seconds, monotonic=monotonic
        )
        self.lineage_seeded: int | None = None
        if seed_lineage is None:
            seed_lineage = queryable
        if seed_lineage:
            self._seed_lineage(cast(QueryStore, store), ingest.lineage_window_seconds)
        spool = settings.data_home / "spool"
        self.hooks = HookSpoolSource(
            spool / "hooks",
            ingest,
            watermarks,
            self.lineage,
            keep_content=settings.content.hooks,
        )
        self.ledger = LedgerSource(ingest, watermarks, self.tracker)
        self.runrecords = RunRecordSource(ingest, watermarks, self.tracker, validator)
        self.transcripts = TranscriptSource(
            settings.transcripts_dir,
            ingest,
            watermarks,
            self.lineage,
            keep_content=settings.content.transcripts,
            monotonic=monotonic,
        )
        self.otlp = OtlpTraceSource(spool / "otlp", ingest, watermarks, self.lineage)
        self._schedule: list[tuple[Source, float]] = [
            (self.hooks, ingest.hooks_seconds),
            (self.ledger, ingest.ledger_seconds),
            (self.runrecords, ingest.runrecord_seconds),
            (self.transcripts, ingest.transcripts_seconds),
            (self.otlp, ingest.transcripts_seconds),
        ]
        self._next_poll: dict[str, float] = {}
        self._next_discovery = 0.0
        self._next_canary: float | None = None
        self.canary_sequence = 0

    def _seed_lineage(self, store: QueryStore, window_seconds: float) -> None:
        """Replay stored hook rows into the resolver; never stop ingest on failure."""
        try:
            self.lineage_seeded = replay_stored_hooks(
                self.lineage, store, window_seconds
            )
        except StoreError as exc:
            LOG.error(
                "lineage resolver not seeded from stored hook events; links whose "
                "spawn was read before this start may come out ambiguous: %s",
                exc,
            )
            return
        LOG.info(
            "lineage resolver seeded with %d stored hook rows", self.lineage_seeded
        )

    # ------------------------------------------------------------ discovery

    def discover(self) -> int:
        """Register new run folders and transcripts; return the runs seen."""
        runs = discover_runs(
            self.settings.workspace_roots,
            self.settings.ingest.discovery_max_depth,
            self.settings.data_home.joinpath(*SPOOL_RUNS_DIR),
            self.settings.data_home.joinpath(*UPLOADED_RUNS_DIR),
        )
        for run in runs:
            self.ledger.track(run)
            self.runrecords.track(run)
        self.transcripts.discover()
        return len(runs)

    # ---------------------------------------------------------------- ticks

    def poll_source(self, source: Source) -> tuple[int, int]:
        """Poll one source now; return (batches, rows) queued."""
        try:
            batches = source.poll(self.writer.has_capacity)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            source.counters.count_error(exc)
            LOG.exception("source %s failed", source.name)
            return 0, 0
        rows = 0
        for batch in batches:
            rows += len(batch.rows)
            self.writer.submit(batch)
        return len(batches), rows

    def poll_all(self) -> tuple[int, int]:
        """Poll every source once, ignoring intervals; return (batches, rows)."""
        batches = rows = 0
        for source, _ in self._schedule:
            polled_batches, polled_rows = self.poll_source(source)
            batches += polled_batches
            rows += polled_rows
        return batches, rows

    def write_canary(self) -> None:
        """Queue one canary reading and the heartbeat readings."""
        now = self._clock()
        self.canary_sequence += 1
        self.writer.submit(canary_batch(self.canary_sequence, now))
        readings: dict[str, dict[str, Any]] = {}
        for source, _ in self._schedule:
            if source is self.otlp:
                continue
            counts = source.counters.take()
            counts["pending_rows"] = self.writer.pending_rows
            counts["store_available"] = self.writer.store_available
            counts["rows_parked"] = sum(self.writer.stats.rows_parked.values())
            counts["rejections"] = sum(self.writer.stats.rejections.values())
            readings[f"ingest.{source.name}"] = counts
        self.writer.submit(heartbeat_batch(readings, now))
        disk = disk_batch(self.settings.data_home, now)
        if disk is not None:
            self.writer.submit(disk)
        self.lineage.prune()

    def tick(self) -> TickReport:
        """Run every due step once and flush."""
        now = self._monotonic()
        if now >= self._next_discovery:
            self.discover()
            self._next_discovery = now + DISCOVERY_SECONDS
        batches = rows = 0
        for source, interval in self._schedule:
            if now >= self._next_poll.get(source.name, 0.0):
                polled_batches, polled_rows = self.poll_source(source)
                batches += polled_batches
                rows += polled_rows
                self._next_poll[source.name] = now + interval
        canary_every = self.settings.ingest.canary_seconds
        if self._next_canary is None:
            self._next_canary = now + canary_every
        elif now >= self._next_canary:
            self.write_canary()
            self._next_canary = now + canary_every
        flushed = self.writer.flush(now)
        if flushed and self.derived is not None and now >= self._next_derive:
            self._next_derive = now + DERIVE_SECONDS
            if self.derive_once(now).batches:
                flushed = self.writer.flush(now)
        return TickReport(batches=batches, rows=rows, flushed=flushed)

    def derive_once(self, monotonic_now: float | None = None) -> RefreshResult:
        """Rebuild the dirty derived rows and queue the changed ones."""
        if self.derived is None:
            return RefreshResult()
        now = self._monotonic() if monotonic_now is None else monotonic_now
        try:
            result = self.derived.refresh(now)
        except StoreError as exc:
            LOG.error("cannot rebuild sessions and runs_index yet: %s", exc)
            return RefreshResult(more=True, failed=True)
        for batch in result.batches:
            self.writer.submit(batch)
        return result

    def run(self, stop: threading.Event) -> None:
        """Tick until ``stop`` is set, then flush what is queued once more."""
        LOG.info(
            "ingest started: %d workspace root(s), transcripts %s",
            len(self.settings.workspace_roots),
            "on" if self.settings.transcripts_dir else "off",
        )
        while not stop.is_set():
            self.tick()
            stop.wait(IDLE_SLEEP_SECONDS)
        if not self.writer.flush():
            LOG.error(
                "stopping with %d rows unstored; they are re-read on restart",
                self.writer.pending_rows,
            )

    def drain(self, timeout_seconds: float, retry_sleep: float = 1.0) -> bool:
        """Read every source to its end and store it; False on timeout.

        Used by the backfill task: polls until a full pass reads nothing new and
        the queue is empty, retrying the store until the deadline.
        """
        deadline = self._monotonic() + timeout_seconds
        self.discover()
        while True:
            queued, _rows = self.poll_all()
            flushed = self.writer.flush()
            pending_derive = derive_failed = False
            if flushed and self.derived is not None:
                derived = self.derive_once()
                pending_derive = derived.more or bool(derived.batches)
                derive_failed = derived.failed
                flushed = self.writer.flush()
            if flushed and queued == 0 and not pending_derive:
                return True
            if self._monotonic() >= deadline:
                return False
            if not flushed or derive_failed:
                time.sleep(retry_sleep)
