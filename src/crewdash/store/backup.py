"""Store backup and restore (``crewdash-svc admin backup`` and ``restore``).

A backup is a directory ``<data home>/backups/<YYYYMMDDTHHMMSSZ>/`` written by
the one-shot admin container over ClickHouse's HTTP interface, so it needs no
server-side backup disk and no privilege beyond the writer user's:

* ``manifest.json``: format, time, database, and per table its ``CREATE``
  statement, row count, file, byte size, and SHA-256;
* ``tables/<table>.native.zst``: every row of the table in ClickHouse's
  ``Native`` format, zstd-compressed;
* ``audit/``: a copy of the audit archive, which
  ``crewdash-svc admin audit-verify --audit-dir`` can verify on its own.

:func:`archive_copy` writes the audit copy alone, as
``<data home>/backups/archive/<YYYYMMDDTHHMMSSZ>/`` with its own manifest (the
daily archive copy). ``store.schedule`` runs both from the sealer: a weekly
store backup and a daily archive copy.

A backup is written under ``<name>.partial`` and renamed when complete; a
failed one is removed. Only the newest ``retention.backups_keep`` complete
store backups are kept, and, separately, as many archive copies.

Restore (the newest backup unless one is named) checks every file's SHA-256
first, then makes the database equal to the backup: it drops the rollup
views and every table, recreates each table from its stored statement, loads
its rows, reinstalls the rollup views, and checks that every row count matches
the manifest. ``upgrade`` restores the backup taken before a failed
migration this way. The audit archive is append-only and is never
overwritten by a restore.

Row counts are the counts queries see (``FINAL`` on ReplacingMergeTree tables,
whose background merges change the raw count). They are exact for a store at
rest; a backup taken while writers run records each table's count when that
table is dumped.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import shutil
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import zstandard

from crewdash.store import rollup
from crewdash.store.client import ChClient, StoreError, quote_ident, scalar
from crewdash.store.retention import VIEW_ENGINES

LOG = logging.getLogger(__name__)

FORMAT_VERSION: Final[int] = 1
MANIFEST: Final[str] = "manifest.json"
TABLES_DIR: Final[str] = "tables"
AUDIT_DIR: Final[str] = "audit"
ARCHIVE_DIR: Final[str] = "archive"
PARTIAL_SUFFIX: Final[str] = ".partial"
STALE_SECONDS: Final[float] = 6 * 3600.0
CHUNK_BYTES: Final[int] = 1 << 20
NAME_FORMAT: Final[str] = "%Y%m%dT%H%M%SZ"
_BACKUP_NAME: Final[re.Pattern[str]] = re.compile(r"^\d{8}T\d{6}Z$")
_CREATE_TABLE: Final[re.Pattern[str]] = re.compile(
    r"^CREATE TABLE\s+"
    r"(?:`?[A-Za-z_][A-Za-z0-9_]*`?\.)?"
    r"`?(?P<name>[A-Za-z_][A-Za-z0-9_]*)`?"
)
EXIT_FAILED: Final[int] = 1


@dataclass(frozen=True)
class TableDump:
    """One table in a backup manifest."""

    name: str
    engine: str
    create: str
    rows: int
    file: str
    bytes: int
    sha256: str


@dataclass
class BackupResult:
    """A finished backup."""

    path: Path
    tables: list[TableDump] = field(default_factory=list)
    audit_files: int = 0
    pruned: list[str] = field(default_factory=list)


@dataclass
class RestoreResult:
    """A finished restore."""

    path: Path
    database: str
    rows: dict[str, int] = field(default_factory=dict)
    dropped: list[str] = field(default_factory=list)


def _sha256_file(path: Path) -> str:
    """Return the SHA-256 hex of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tables_with_engines(client: ChClient, database: str) -> list[tuple[str, str, str]]:
    """Return ``(name, engine, create statement)`` for every table and view."""
    rows = client.query(
        "SELECT name, engine, create_table_query FROM system.tables "
        "WHERE database = {db:String} AND NOT is_temporary ORDER BY name",
        parameters={"db": database},
    ).result_rows
    return [(str(row[0]), str(row[1]), str(row[2])) for row in rows]


def _stream_query(client: ChClient, sql: str) -> Iterator[bytes]:
    """Yield the raw bytes of a query result in chunks."""
    raw_stream = getattr(client, "raw_stream", None)
    if raw_stream is None:
        yield client.raw_query(sql, fmt="Native")
        return
    stream = raw_stream(sql, fmt="Native")
    try:
        if hasattr(stream, "read"):
            while True:
                chunk = stream.read(CHUNK_BYTES)
                if not chunk:
                    break
                yield chunk
        else:
            yield from stream
    finally:
        close = getattr(stream, "close", None)
        if close is not None:
            close()


def logical_count(client: ChClient, database: str, table: str, engine: str) -> int:
    """Return a table's row count as queries see it.

    ReplacingMergeTree tables are counted with ``FINAL``: background merges
    collapse replaced rows at any time, so the raw count is not stable, while
    the deduplicated count is the same before a backup and after its restore.
    """
    qualified = f"{quote_ident(database)}.{quote_ident(table)}"
    final = " FINAL" if "Replacing" in engine else ""
    sql = f"SELECT count() FROM {qualified}{final}"  # nosec B608
    return int(scalar(client, sql) or 0)


def dump_table(  # pylint: disable=too-many-arguments
    client: ChClient, database: str, table: str, engine: str, path: Path
) -> int:
    """Write every row of ``table`` to ``path`` (Native, zstd); return the count."""
    qualified = f"{quote_ident(database)}.{quote_ident(table)}"
    rows = logical_count(client, database, table, engine)
    compressor = zstandard.ZstdCompressor(level=3)
    with path.open("wb") as handle, compressor.stream_writer(handle) as writer:
        for chunk in _stream_query(client, f"SELECT * FROM {qualified}"):  # nosec B608
            writer.write(chunk)
    return rows


def copy_audit(audit_dir: Path, destination: Path) -> int:
    """Copy the audit archive into a backup; return the number of files."""
    if not audit_dir.is_dir():
        return 0
    count = 0
    for source in sorted(audit_dir.rglob("*")):
        if not source.is_file() or source.name.startswith("."):
            continue
        target = destination / source.relative_to(audit_dir)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        count += 1
    return count


def list_backups(backups_dir: Path) -> list[Path]:
    """Return the complete backups in ``backups_dir``, oldest first."""
    if not backups_dir.is_dir():
        return []
    return sorted(
        path
        for path in backups_dir.iterdir()
        if path.is_dir()
        and _BACKUP_NAME.match(path.name)
        and (path / MANIFEST).is_file()
    )


def prune_backups(backups_dir: Path, keep: int) -> list[str]:
    """Delete all but the newest ``keep`` complete backups; return their names."""
    backups = list_backups(backups_dir)
    doomed = backups[: max(len(backups) - max(keep, 1), 0)]
    for path in doomed:
        shutil.rmtree(path)
        LOG.info("removed old backup %s", path.name)
    return [path.name for path in doomed]


def _start_partial(backups_dir: Path, stamp: str) -> tuple[Path, Path]:
    """Return ``(final, partial)`` for a new backup and create the partial dir.

    Partial directories left by runs that died (older than six hours, so a
    backup still running in another container is left alone) are removed.
    """
    final = backups_dir / stamp
    if final.exists():
        raise StoreError(f"backup {final} already exists")
    if backups_dir.is_dir():
        for stale in backups_dir.glob(f"*{PARTIAL_SUFFIX}"):
            name = stale.name.removesuffix(PARTIAL_SUFFIX)
            age = time.time() - stale.stat().st_mtime
            if stale.is_dir() and _BACKUP_NAME.match(name) and age > STALE_SECONDS:
                shutil.rmtree(stale)
    partial = backups_dir / f"{stamp}{PARTIAL_SUFFIX}"
    partial.mkdir(parents=True)
    return final, partial


@dataclass
class ArchiveResult:
    """A finished standalone archive copy."""

    path: Path
    audit_files: int = 0
    pruned: list[str] = field(default_factory=list)


def archive_copy(
    audit_dir: Path,
    backups_dir: Path,
    *,
    keep: int = 8,
    now: datetime | None = None,
) -> ArchiveResult:
    """Copy the audit archive into ``<backups>/archive/<stamp>/`` (the daily copy).

    The copy carries a manifest with every file's SHA-256 and verifies on its
    own with ``audit-verify --audit-dir``. Archive copies are pruned
    separately from store backups, to the newest ``keep``.
    """
    archive_root = backups_dir / ARCHIVE_DIR
    stamp = (now or datetime.now(UTC)).strftime(NAME_FORMAT)
    final, partial = _start_partial(archive_root, stamp)
    try:
        count = copy_audit(audit_dir, partial / AUDIT_DIR)
        files = [
            {
                "path": str(path.relative_to(partial)),
                "bytes": path.stat().st_size,
                "sha256": _sha256_file(path),
            }
            for path in sorted((partial / AUDIT_DIR).rglob("*"))
            if path.is_file()
        ]
        manifest = {
            "format": FORMAT_VERSION,
            "kind": "archive",
            "created": stamp,
            "audit_files": count,
            "files": files,
        }
        (partial / MANIFEST).write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        partial.rename(final)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    result = ArchiveResult(path=final, audit_files=count)
    result.pruned = prune_backups(archive_root, keep)
    LOG.info("archive copy %s written: %d files", final.name, count)
    return result


def backup(  # pylint: disable=too-many-arguments
    client: ChClient,
    database: str,
    backups_dir: Path,
    *,
    audit_dir: Path | None = None,
    keep: int = 8,
    now: datetime | None = None,
) -> BackupResult:
    """Write one backup of ``database`` (and the audit archive) and prune old ones.

    A failed backup removes its partial directory and raises.
    """
    stamp = (now or datetime.now(UTC)).strftime(NAME_FORMAT)
    final, partial = _start_partial(backups_dir, stamp)
    try:
        result = _write_backup(client, database, partial, audit_dir, stamp)
        partial.rename(final)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    result.path = final
    result.pruned = prune_backups(backups_dir, keep)
    LOG.info("backup %s written: %d tables", final.name, len(result.tables))
    return result


def _write_backup(
    client: ChClient,
    database: str,
    partial: Path,
    audit_dir: Path | None,
    stamp: str,
) -> BackupResult:
    """Dump every table and the audit archive into ``partial``."""
    (partial / TABLES_DIR).mkdir(parents=True)
    result = BackupResult(path=partial)
    views: list[dict[str, str]] = []
    for name, engine, create in _tables_with_engines(client, database):
        if engine in VIEW_ENGINES:
            views.append({"name": name, "engine": engine, "create": create})
            continue
        relative = f"{TABLES_DIR}/{name}.native.zst"
        target = partial / relative
        rows = dump_table(client, database, name, engine, target)
        result.tables.append(
            TableDump(
                name=name,
                engine=engine,
                create=create,
                rows=rows,
                file=relative,
                bytes=target.stat().st_size,
                sha256=_sha256_file(target),
            )
        )
    if audit_dir is not None:
        result.audit_files = copy_audit(audit_dir, partial / AUDIT_DIR)
    manifest: dict[str, Any] = {
        "format": FORMAT_VERSION,
        "created": stamp,
        "database": database,
        "server_version": str(scalar(client, "SELECT version()") or ""),
        "tables": [table.__dict__ for table in result.tables],
        "views": views,
        "audit_files": result.audit_files,
    }
    (partial / MANIFEST).write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return result


def load_manifest(path: Path) -> dict[str, Any]:
    """Read and check a backup's manifest, including every file's SHA-256."""
    try:
        manifest = json.loads((path / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StoreError(f"cannot read the manifest of backup {path}: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT_VERSION:
        raise StoreError(f"backup {path} has an unknown manifest format")
    for table in manifest.get("tables", []):
        file_path = path / str(table["file"])
        if not file_path.is_file():
            raise StoreError(f"backup {path.name} is missing {table['file']}")
        if _sha256_file(file_path) != table["sha256"]:
            raise StoreError(
                f"backup {path.name}: {table['file']} does not match its hash"
            )
    return manifest


def _retarget(create: str, database: str) -> str:
    """Rewrite a stored ``CREATE TABLE db.name`` to create ``database``.``name``."""
    match = _CREATE_TABLE.match(create)
    if match is None:
        raise StoreError(f"unexpected CREATE statement in backup: {create[:60]!r}")
    name = match.group("name")
    return (
        f"CREATE TABLE {quote_ident(database)}.{quote_ident(name)}"
        + create[match.end() :]
    )


def _decompressed_chunks(path: Path) -> Iterator[bytes]:
    """Yield the decompressed bytes of a table dump in chunks."""
    decompressor = zstandard.ZstdDecompressor()
    with path.open("rb") as handle, decompressor.stream_reader(handle) as reader:
        while True:
            chunk = reader.read(CHUNK_BYTES)
            if not chunk:
                break
            yield chunk


def _drop_everything(client: ChClient, database: str) -> list[str]:
    """Drop every view, then every table, of ``database``; return the names."""
    dropped: list[str] = []
    entries = _tables_with_engines(client, database)
    views = [name for name, engine, _create in entries if engine in VIEW_ENGINES]
    tables = [name for name, engine, _create in entries if engine not in VIEW_ENGINES]
    for name in views:
        client.command(
            f"DROP VIEW IF EXISTS {quote_ident(database)}.{quote_ident(name)}"
        )
    for name in tables:
        client.command(
            f"DROP TABLE IF EXISTS {quote_ident(database)}.{quote_ident(name)}"
        )
    dropped.extend(views + tables)
    return dropped


def restore(client: ChClient, database: str, path: Path) -> RestoreResult:
    """Make ``database`` equal to the backup at ``path`` and check row counts.

    ``client`` must be bound to ``database``.
    """
    manifest = load_manifest(path)
    result = RestoreResult(path=path, database=database)
    result.dropped = _drop_everything(client, database)
    for table in manifest["tables"]:
        name = str(table["name"])
        client.command(_retarget(str(table["create"]), database))
        if int(table["rows"]) > 0:
            client.raw_insert(
                quote_ident(name),
                insert_block=_decompressed_chunks(path / str(table["file"])),
                fmt="Native",
            )
        result.rows[name] = logical_count(client, database, name, str(table["engine"]))
    rollup.ensure_views(client, database, force=True)
    mismatched = {
        str(table["name"]): (int(table["rows"]), result.rows[str(table["name"])])
        for table in manifest["tables"]
        if result.rows[str(table["name"])] != int(table["rows"])
    }
    if mismatched:
        raise StoreError(f"restored row counts differ from the backup: {mismatched}")
    LOG.info("restored backup %s into %s", path.name, database)
    return result


def resolve_backup(backups_dir: Path, name: str | None) -> Path:
    """Return the named backup, or the newest one."""
    if name:
        candidate = backups_dir / name
        if not _BACKUP_NAME.match(name) or not (candidate / MANIFEST).is_file():
            raise StoreError(f"no backup named {name} in {backups_dir}")
        return candidate
    backups = list_backups(backups_dir)
    if not backups:
        raise StoreError(f"no backup found in {backups_dir}")
    return backups[-1]


# --------------------------------------------------------------------------
# crewdash-svc admin backup | restore
# --------------------------------------------------------------------------


def _run_backup(args: argparse.Namespace) -> int:
    """Handle ``crewdash-svc admin backup``."""
    from crewdash.config import load_settings  # pylint: disable=import-outside-toplevel
    from crewdash.store.client import (  # pylint: disable=import-outside-toplevel
        connect_with_retry,
        target_from_settings,
    )

    settings = load_settings()
    target = target_from_settings(settings, "writer")
    client = connect_with_retry(target)
    try:
        result = backup(
            client,
            target.database,
            Path(args.backups_dir or settings.data_home / "backups"),
            audit_dir=settings.data_home / "audit",
            keep=settings.retention.backups_keep,
        )
    except StoreError as exc:
        LOG.error("backup failed: %s", exc)
        return EXIT_FAILED
    finally:
        client.close()
    print(f"backup written: {result.path}")
    return 0


def _run_restore(args: argparse.Namespace) -> int:
    """Handle ``crewdash-svc admin restore [backup]``."""
    from crewdash.config import load_settings  # pylint: disable=import-outside-toplevel
    from crewdash.store.client import (  # pylint: disable=import-outside-toplevel
        connect_with_retry,
        target_from_settings,
    )

    settings = load_settings()
    backups_dir = Path(args.backups_dir or settings.data_home / "backups")
    target = target_from_settings(settings, "writer")
    client = connect_with_retry(target)
    try:
        path = resolve_backup(backups_dir, args.backup)
        result = restore(client, target.database, path)
    except StoreError as exc:
        LOG.error("restore failed: %s", exc)
        return EXIT_FAILED
    finally:
        client.close()
    print(f"restored {result.path.name}: {sum(result.rows.values())} rows")
    return 0


def register(subparsers: Any) -> None:
    """Add the ``backup`` and ``restore`` admin tasks (idempotent).

    ``contracts/cli.yaml`` names this module for both tasks, so a caller that
    registers per task calls this twice; existing parsers are kept.
    """
    choices = getattr(subparsers, "choices", None) or {}
    if "backup" not in choices:
        parser = subparsers.add_parser(
            "backup", help="Write a store backup and an archive copy into backups/."
        )
        parser.add_argument("--backups-dir", help="override <data home>/backups")
        parser.set_defaults(func=_run_backup)
    if "restore" not in choices:
        parser = subparsers.add_parser(
            "restore", help="Restore a backup (the newest unless one is named)."
        )
        parser.add_argument("backup", nargs="?", help="backup name (YYYYMMDDTHHMMSSZ)")
        parser.add_argument("--backups-dir", help="override <data home>/backups")
        parser.set_defaults(func=_run_restore)
