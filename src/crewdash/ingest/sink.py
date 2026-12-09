"""Batched, buffered writes to the store.

Sources hand the writer ``Batch`` objects: rows for one table plus the
watermark commit that becomes true once those rows are stored. The writer keeps
batches in order in a bounded queue. ``flush`` inserts them oldest first and
runs each commit only after its insert succeeded; when the store is down the
queue is kept and retried with a growing back-off, so nothing read is lost and
no watermark moves past an unstored line. While the queue is over its
row limit the service stops reading new lines; the source files themselves are
the overflow buffer.

Before inserting into an ``event_id`` table the writer asks the store which
ids it already holds and drops those rows, so a replay or a backfill adds no
rows; each insert also carries a deterministic ``insert_deduplication_token``.
Counts still use ``uniqExact(event_id)`` or ``FINAL``, because
``ReplacingMergeTree`` merges any remaining duplicates only eventually.

Failures are told apart. A connection-level failure (refused, unreachable,
timed out, the driver's ``OperationalError``) is an outage: the queue is kept
and retried. A server exception for one statement (a ClickHouse error code)
is a defect: it is logged with the table and the code, retried
``MAX_REJECTED_ATTEMPTS`` times, and then the batch is parked as JSON lines
under ``spool/deadletter/`` in the data home (its watermark commit runs, since
the rows are kept there) so the rest of the queue keeps moving. A rejected
``event_id`` lookup does not park anything: the batch is inserted without it,
and ``ReplacingMergeTree`` collapses any duplicate.

Read parameters (id and key lists) are sent in pieces bounded by count and by
encoded size (``param_chunks``), because ClickHouse's HTTP interface limits the
size of one form field.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import re
import string
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Final, Protocol

from crewdash.ingest.common import utc_now
from crewdash.ingest.schema import DEDUP_KEY_COLUMN, TABLE_COLUMNS

LOG = logging.getLogger(__name__)

DEFAULT_MAX_PENDING_ROWS: Final[int] = 100_000
INSERT_CHUNK_ROWS: Final[int] = 5_000
BACKOFF_START_SECONDS: Final[float] = 1.0
BACKOFF_MAX_SECONDS: Final[float] = 30.0
CLICKHOUSE_MODULE: Final[str] = "clickhouse_connect"
MAX_PARAM_ITEMS: Final[int] = 1_000
MAX_PARAM_BYTES: Final[int] = 64 * 1024
"""Bound of one array parameter, encoded; ClickHouse's default
``http_max_field_value_size`` is 128 KiB (unverified on the pinned image)."""
MAX_REJECTED_ATTEMPTS: Final[int] = 3
DEADLETTER_DIR: Final[str] = "deadletter"
_UNRESERVED: Final[frozenset[str]] = frozenset(
    string.ascii_letters + string.digits + "-_.~"
)
_SERVER_CODE: Final[re.Pattern[str]] = re.compile(r"(?:error code|Code:)\s*(\d+)")
_GATEWAY_STATUS: Final[re.Pattern[str]] = re.compile(r"response code (?:502|503|504)\b")


def _encoded_size(value: str) -> int:
    """Return the URL-encoded size of one quoted array element (with its comma)."""
    if value.isascii() and all(ch in _UNRESERVED for ch in value):
        return len(value) + 9
    return 9 + sum(
        1 if ch in _UNRESERVED else 3 * len(ch.encode("utf-8")) for ch in value
    )


def param_chunks(
    values: Sequence[str],
    max_items: int = MAX_PARAM_ITEMS,
    max_bytes: int = MAX_PARAM_BYTES,
) -> Iterator[list[str]]:
    """Yield pieces of ``values`` bounded by count and by encoded size."""
    piece: list[str] = []
    size = 0
    for value in values:
        cost = _encoded_size(value)
        if piece and (len(piece) >= max_items or size + cost > max_bytes):
            yield piece
            piece, size = [], 0
        piece.append(value)
        size += cost
    if piece:
        yield piece


_EXISTING_ID_QUERIES: Final[dict[str, str]] = {
    "ledger_events": (
        "SELECT DISTINCT event_id FROM ledger_events "
        "WHERE has({keys:Array(String)}, run_key) "
        "AND has({ids:Array(String)}, event_id)"
    ),
    "run_records": (
        "SELECT DISTINCT event_id FROM run_records "
        "WHERE has({keys:Array(String)}, run_key) "
        "AND has({ids:Array(String)}, event_id)"
    ),
    "hook_events": (
        "SELECT DISTINCT event_id FROM hook_events "
        "WHERE has({keys:Array(String)}, session_id) "
        "AND has({ids:Array(String)}, event_id)"
    ),
    "transcript_meta": (
        "SELECT DISTINCT event_id FROM transcript_meta "
        "WHERE has({keys:Array(String)}, session_id) "
        "AND has({ids:Array(String)}, event_id)"
    ),
}
"""Static queries (no identifier is formatted in at run time)."""


class StoreError(RuntimeError):
    """Raised when the store cannot take an insert or answer a query."""


class StoreUnavailable(StoreError):
    """A connection-level failure: the store cannot be reached right now."""


class StoreRejected(StoreError):
    """The store answered with a server exception for one statement."""

    def __init__(self, message: str, *, table: str = "", code: str = "") -> None:
        """Keep the table and the ClickHouse error code ('' when none was sent)."""
        super().__init__(message)
        self.table = table
        self.code = code


def is_connection_error(exc: BaseException) -> bool:
    """Return True for refused, unreachable, timed-out, or gateway failures."""
    if isinstance(exc, OSError):
        return True
    names = {cls.__name__ for cls in type(exc).__mro__}
    if "OperationalError" in names:
        return True
    return _GATEWAY_STATUS.search(str(exc)) is not None


def classify(action: str, table: str, exc: BaseException) -> StoreError:
    """Return ``StoreUnavailable`` or ``StoreRejected`` for a driver exception."""
    message = _describe(action, exc)
    if is_connection_error(exc):
        return StoreUnavailable(message)
    match = _SERVER_CODE.search(str(exc))
    return StoreRejected(message, table=table, code=match.group(1) if match else "")


class Store(Protocol):
    """The two store calls ingest needs."""

    def insert(
        self,
        table: str,
        columns: Sequence[str],
        rows: Sequence[Sequence[object]],
        token: str,
    ) -> None:
        """Insert rows; raise ``StoreError`` when the store cannot take them."""

    def existing_ids(
        self, table: str, keys: Sequence[str], ids: Sequence[str]
    ) -> set[str]:
        """Return the subset of ``ids`` already stored under the given key values."""


Row = dict[str, Any]


@dataclass
class Batch:
    """Rows for one table and the commit to run once they are stored."""

    table: str
    rows: list[Row]
    token: str
    on_commit: Callable[[], None] | None = None
    prepare: Callable[[Row, datetime], None] | None = None
    dedupe: bool = True
    attempts: int = field(default=0, init=False)


def batch_token(table: str, *parts: object) -> str:
    """Return a deterministic ``insert_deduplication_token`` for a batch."""
    text = "\x1f".join([table, *(str(part) for part in parts)])
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def rows_token(table: str, rows: Iterable[Row], key: str = "event_id") -> str:
    """Return a token derived from the ids of the rows in a batch."""
    return batch_token(table, *(str(row.get(key, "")) for row in rows))


@dataclass
class WriterStats:
    """What the writer reports: store availability, failures, rows per table."""

    store_available: bool = True
    failures: int = 0
    rows_written: dict[str, int] = field(default_factory=dict)
    rows_skipped: dict[str, int] = field(default_factory=dict)
    rejections: dict[str, int] = field(default_factory=dict)
    rows_parked: dict[str, int] = field(default_factory=dict)
    lookup_failures: int = 0


@dataclass
class _Backoff:
    """When the store may be tried again after a failure, and the next delay."""

    retry_at: float = 0.0
    delay: float = BACKOFF_START_SECONDS

    def failed(self, monotonic_now: float | None) -> None:
        """Schedule the next try (when a time is given) and double the delay."""
        if monotonic_now is not None:
            self.retry_at = monotonic_now + self.delay
        self.delay = min(self.delay * 2, BACKOFF_MAX_SECONDS)

    def succeeded(self) -> None:
        """Start the delay over after a stored batch."""
        self.delay = BACKOFF_START_SECONDS


@dataclass
class DeadLetter:
    """Where rejected batches are parked: JSON lines per table and UTC day.

    Without a directory (tests), parked batches are kept in ``parked``.
    """

    directory: Path | None = None
    parked: list[Batch] = field(default_factory=list)

    def park(self, batch: Batch, error: StoreRejected, now: datetime) -> Path | None:
        """Write the batch's rows; raise ``OSError`` when they cannot be kept."""
        if self.directory is None:
            self.parked.append(batch)
            return None
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"{batch.table}-{now:%Y-%m-%d}.jsonl"
        head = {
            "table": batch.table,
            "code": error.code,
            "error": str(error),
            "parked_at": now.isoformat(),
        }
        with path.open("a", encoding="utf-8") as handle:
            for row in batch.rows:
                handle.write(json.dumps({**head, "row": row}, default=str) + "\n")
        return path


class BufferedWriter:  # pylint: disable=too-many-instance-attributes
    """Ordered queue of batches with commit-after-store semantics."""

    def __init__(
        self,
        store: Store,
        *,
        max_pending_rows: int = DEFAULT_MAX_PENDING_ROWS,
        clock: Callable[[], datetime] = utc_now,
        deadletter_dir: Path | None = None,
    ) -> None:
        """Write through ``store``; refuse new reads above ``max_pending_rows``.

        Batches the store keeps rejecting are parked in ``deadletter_dir``.
        """
        self._store = store
        self._queue: deque[Batch] = deque()
        self._max_pending = max_pending_rows
        self._clock = clock
        self.stats = WriterStats()
        self.listeners: list[Callable[[Batch], None]] = []
        self._backoff = _Backoff()
        self.deadletter = DeadLetter(deadletter_dir)

    @property
    def store_available(self) -> bool:
        """False from a failed insert until the next stored batch."""
        return self.stats.store_available

    @property
    def failures(self) -> int:
        """Failed store attempts since the writer started."""
        return self.stats.failures

    @property
    def rows_written(self) -> dict[str, int]:
        """Rows stored per table."""
        return self.stats.rows_written

    @property
    def rows_skipped(self) -> dict[str, int]:
        """Rows dropped per table because the store already held their id."""
        return self.stats.rows_skipped

    @property
    def pending_rows(self) -> int:
        """Rows queued and not yet stored."""
        return sum(len(batch.rows) for batch in self._queue)

    @property
    def pending_batches(self) -> int:
        """Batches queued and not yet stored."""
        return len(self._queue)

    def has_capacity(self) -> bool:
        """True while sources may read more lines into the queue."""
        return self.pending_rows < self._max_pending

    def submit(self, batch: Batch) -> None:
        """Queue a batch; an empty batch commits at once if nothing is pending."""
        if batch.table not in TABLE_COLUMNS:
            raise ValueError(f"ingest does not write table {batch.table!r}")
        if not batch.rows and not self._queue:
            if batch.on_commit is not None:
                batch.on_commit()
            return
        self._queue.append(batch)

    def flush(self, monotonic_now: float | None = None) -> bool:
        """Store queued batches in order; return True when the queue is empty.

        ``monotonic_now`` (seconds) drives the retry back-off after a failure;
        None retries at once.
        """
        if monotonic_now is not None and monotonic_now < self._backoff.retry_at:
            return not self._queue
        while self._queue:
            batch = self._queue[0]
            try:
                self._write(batch)
            except StoreRejected as exc:
                if not self._rejected(batch, exc):
                    self._backoff.failed(monotonic_now)
                    return False
                continue
            except StoreError as exc:
                batch.attempts += 1
                self.stats.failures += 1
                if self.stats.store_available:
                    LOG.error(
                        "store unavailable; buffering %d rows: %s",
                        self.pending_rows,
                        exc,
                    )
                self.stats.store_available = False
                self._backoff.failed(monotonic_now)
                return False
            self._queue.popleft()
            if batch.on_commit is not None:
                batch.on_commit()
            for listener in self.listeners:
                listener(batch)
            if not self.stats.store_available:
                LOG.info("store available again; catching up")
            self.stats.store_available = True
            self._backoff.succeeded()
        return True

    def _rejected(self, batch: Batch, exc: StoreRejected) -> bool:
        """Count a server rejection; park the batch after the last attempt.

        Returns True when the batch left the queue (parked), False when it stays
        at the head for another attempt (or because parking failed).
        """
        batch.attempts += 1
        self.stats.failures += 1
        counts = self.stats.rejections
        counts[batch.table] = counts.get(batch.table, 0) + 1
        LOG.error(
            "store rejected %d rows for %s (ClickHouse code %s), attempt %d of %d: %s",
            len(batch.rows),
            batch.table,
            exc.code or "none",
            batch.attempts,
            MAX_REJECTED_ATTEMPTS,
            exc,
        )
        if batch.attempts < MAX_REJECTED_ATTEMPTS:
            return False
        try:
            path = self.deadletter.park(batch, exc, self._clock())
        except OSError as error:
            LOG.error(
                "cannot park rejected rows for %s; keeping them: %s", batch.table, error
            )
            return False
        self._queue.popleft()
        parked = self.stats.rows_parked
        parked[batch.table] = parked.get(batch.table, 0) + len(batch.rows)
        LOG.error(
            "parked %d rejected rows for %s in %s; the queue moves on",
            len(batch.rows),
            batch.table,
            path or "memory",
        )
        if batch.on_commit is not None:
            batch.on_commit()
        return True

    def _write(self, batch: Batch) -> None:
        """Insert one batch (deduplicated against stored ids)."""
        rows = batch.rows
        if batch.dedupe and batch.table in DEDUP_KEY_COLUMN and rows:
            try:
                rows = self._drop_stored(batch.table, rows)
            except StoreRejected as exc:
                self.stats.lookup_failures += 1
                LOG.error(
                    "event_id lookup in %s rejected (ClickHouse code %s); inserting "
                    "%d rows without it, duplicates collapse on merge: %s",
                    batch.table,
                    exc.code or "none",
                    len(rows),
                    exc,
                )
                unique: dict[str, Row] = {}
                for row in rows:
                    unique.setdefault(str(row["event_id"]), row)
                rows = list(unique.values())
        if not rows:
            return
        columns = TABLE_COLUMNS[batch.table]
        stored_at = self._clock()
        for row in rows:
            row["ingested_at"] = stored_at
            if batch.prepare is not None:
                batch.prepare(row, stored_at)
        for start in range(0, len(rows), INSERT_CHUNK_ROWS):
            chunk = rows[start : start + INSERT_CHUNK_ROWS]
            values = [[row.get(column) for column in columns] for row in chunk]
            token = batch.token if start == 0 else f"{batch.token}:{start}"
            self._store.insert(batch.table, columns, values, token)
        written = self.stats.rows_written
        written[batch.table] = written.get(batch.table, 0) + len(rows)

    def _drop_stored(self, table: str, rows: list[Row]) -> list[Row]:
        """Return the rows whose ``event_id`` the store does not hold yet."""
        key_column = DEDUP_KEY_COLUMN[table]
        keys = sorted({str(row[key_column]) for row in rows})
        ids = [str(row["event_id"]) for row in rows]
        stored = self._store.existing_ids(table, keys, ids)
        seen: set[str] = set()
        fresh: list[Row] = []
        for row in rows:
            event_id = str(row["event_id"])
            if event_id in stored or event_id in seen:
                continue
            seen.add(event_id)
            fresh.append(row)
        skipped = len(rows) - len(fresh)
        if skipped:
            counts = self.stats.rows_skipped
            counts[table] = counts.get(table, 0) + skipped
        return fresh


def _describe(action: str, exc: BaseException) -> str:
    """Return a one-line failure message, capped so no long payload is logged."""
    text = " ".join(str(exc).split())
    return f"{action} failed: {type(exc).__name__}: {text[:300]}"


def _read_secret(path: Path) -> str:
    """Return a Compose secret file's content without its trailing newline."""
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise StoreError(f"cannot read store secret {path}: {exc}") from exc


class ClickHouseStore:
    """``Store`` over ClickHouse's HTTP interface (``clickhouse_connect``).

    The client is created on first use and again after a failure, so the
    service starts and buffers even while ClickHouse is still starting.
    """

    def __init__(
        self,
        client_factory: Callable[[], Any] | None = None,
        *,
        client: Any = None,
    ) -> None:
        """Use an existing ``client`` or create one with ``client_factory``."""
        if client is None and client_factory is None:
            raise ValueError("ClickHouseStore needs a client or a client factory")
        self._factory = client_factory
        self._client = client

    @classmethod
    def from_settings(cls, store_settings: Any) -> ClickHouseStore:
        """Build a store that connects as the writer user from ``Settings.store``."""
        password_file = Path(store_settings.secrets_dir) / store_settings.writer_user

        def factory() -> Any:
            driver = importlib.import_module(CLICKHOUSE_MODULE)
            return driver.get_client(
                host=store_settings.host,
                port=store_settings.http_port,
                username=store_settings.writer_user,
                password=_read_secret(password_file),
                database=store_settings.database,
            )

        return cls(factory)

    def _connected(self) -> Any:
        """Return the client, connecting first when needed."""
        if self._client is None:
            if self._factory is None:
                raise StoreError("no ClickHouse client available")
            try:
                self._client = self._factory()
            except StoreError as exc:
                raise StoreUnavailable(str(exc)) from exc
            except Exception as exc:  # pylint: disable=broad-exception-caught
                raise StoreUnavailable(_describe("connect", exc)) from exc
        return self._client

    def _reset(self) -> None:
        """Drop the client after a failure so the next call reconnects."""
        if self._factory is None:
            return
        client, self._client = self._client, None
        if client is not None:
            try:
                client.close()
            except Exception:  # pylint: disable=broad-exception-caught
                LOG.debug("closing a failed ClickHouse client raised", exc_info=True)

    def insert(
        self,
        table: str,
        columns: Sequence[str],
        rows: Sequence[Sequence[object]],
        token: str,
    ) -> None:
        """Insert rows with a deduplication token."""
        client = self._connected()
        try:
            client.insert(
                table,
                [list(row) for row in rows],
                column_names=list(columns),
                settings={"insert_deduplication_token": token},
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            error = classify(f"insert into {table}", table, exc)
            if isinstance(error, StoreUnavailable):
                self._reset()
            raise error from exc

    def existing_ids(
        self, table: str, keys: Sequence[str], ids: Sequence[str]
    ) -> set[str]:
        """Return the ids already stored for the given key values.

        Keys and ids are sent in bounded pieces (``param_chunks``) and the
        answers are united.
        """
        query = _EXISTING_ID_QUERIES.get(table)
        if query is None:
            raise ValueError(f"no event_id lookup for table {table!r}")
        found: set[str] = set()
        id_pieces = list(param_chunks(list(dict.fromkeys(ids))))
        for key_piece in param_chunks(sorted(set(keys))):
            for id_piece in id_pieces:
                parameters: dict[str, object] = {"keys": key_piece, "ids": id_piece}
                rows = self._run(query, parameters, f"lookup in {table}", table)
                found.update(str(row[0]) for row in rows)
        return found

    def query(
        self, sql: str, parameters: Mapping[str, object]
    ) -> list[tuple[Any, ...]]:
        """Run a read query with server-side parameters; return its rows."""
        return self._run(sql, dict(parameters), "query", "")

    def _run(
        self, sql: str, parameters: dict[str, object], action: str, table: str
    ) -> list[tuple[Any, ...]]:
        """Run one read query, classifying any failure."""
        client = self._connected()
        try:
            result = client.query(sql, parameters=parameters)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            error = classify(action, table, exc)
            if isinstance(error, StoreUnavailable):
                self._reset()
            raise error from exc
        return [tuple(row) for row in result.result_rows]
