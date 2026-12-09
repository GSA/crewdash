"""Versioned, forward-only migrations from ``contracts/ddl``.

Each ``NNN_name.sql`` file is one migration whose version is ``NNN``. Files that
hold only comments (``000_otel_exporter_tables.sql``: the collector's exporter
owns those tables) are skipped. Applied migrations are recorded in
``schema_migrations`` with a SHA-256 checksum of their statements (comments
stripped, so a changed stamp is not a change). Nothing is ever rolled back: a
migration that was applied and later changed is refused, and an upgrade that
fails is undone by restoring the backup taken before it (``store.backup``).

``crewdash-svc migrate`` runs :func:`migrate`, then makes sure the rollup views
exist (``store.rollup``) and that table TTLs follow ``crewdash.yaml``
(``store.retention``).
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from crewdash.store.client import ChClient, StoreError, quote_ident

LOG = logging.getLogger(__name__)

MIGRATIONS_TABLE: Final[str] = "schema_migrations"
KIND_DDL: Final[str] = "ddl"
KIND_VIEW: Final[str] = "view"
_FILE_NAME: Final[re.Pattern[str]] = re.compile(r"^(\d{3,})_([a-z0-9_]+)\.sql$")

SCHEMA_MIGRATIONS_DDL: Final[str] = f"""
CREATE TABLE IF NOT EXISTS {MIGRATIONS_TABLE}
(
    version String,
    name String,
    kind LowCardinality(String),
    checksum String,
    statements UInt32,
    duration_ms UInt64,
    applied_at DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(applied_at)
ORDER BY version
""".strip()
"""Retention: indefinite (the record of what the schema is)."""


def repo_root() -> Path:
    """Return the directory that holds ``contracts/`` (repository or image)."""
    return Path(__file__).resolve().parents[3]


def default_ddl_dir() -> Path:
    """Return ``contracts/ddl`` next to the installed source tree."""
    return repo_root() / "contracts" / "ddl"


def strip_sql_comments(text: str) -> str:
    """Remove ``--`` comments outside single quotes and drop blank lines."""
    lines: list[str] = []
    for line in text.splitlines():
        in_quote = False
        cut = len(line)
        for index, char in enumerate(line):
            if char == "'":
                in_quote = not in_quote
            elif not in_quote and line.startswith("--", index):
                cut = index
                break
        kept = line[:cut].rstrip()
        if kept:
            lines.append(kept)
    return "\n".join(lines)


def split_statements(text: str) -> list[str]:
    """Split comment-free SQL on semicolons outside single quotes."""
    statements: list[str] = []
    current: list[str] = []
    in_quote = False
    for char in text:
        if char == "'":
            in_quote = not in_quote
        if char == ";" and not in_quote:
            statement = "".join(current).strip()
            if statement:
                statements.append(statement)
            current = []
            continue
        current.append(char)
    tail = "".join(current).strip()
    if tail:
        statements.append(tail)
    return statements


@dataclass(frozen=True)
class Migration:
    """One migration file: its version, name, and statements."""

    version: str
    name: str
    path: Path
    statements: tuple[str, ...]

    @property
    def checksum(self) -> str:
        """SHA-256 over the statements, so comment edits do not count."""
        digest = hashlib.sha256()
        for statement in self.statements:
            digest.update(statement.encode("utf-8"))
            digest.update(b"\x00")
        return digest.hexdigest()


def load_migrations(ddl_dir: Path | None = None) -> list[Migration]:
    """Return every migration in ``ddl_dir`` in version order.

    A file whose name is not ``NNN_name.sql``, or two files with one version,
    is an error. Comment-only files are skipped.
    """
    directory = ddl_dir or default_ddl_dir()
    if not directory.is_dir():
        raise StoreError(f"migration directory not found: {directory}")
    migrations: list[Migration] = []
    seen: dict[str, str] = {}
    for path in sorted(directory.glob("*.sql")):
        match = _FILE_NAME.match(path.name)
        if match is None:
            raise StoreError(f"migration file name must be NNN_name.sql: {path.name}")
        version, name = match.group(1), match.group(2)
        if version in seen:
            raise StoreError(
                f"migration version {version} used twice: {seen[version]}, {path.name}"
            )
        seen[version] = path.name
        statements = split_statements(
            strip_sql_comments(path.read_text(encoding="utf-8"))
        )
        if not statements:
            LOG.debug("skipping comment-only migration %s", path.name)
            continue
        migrations.append(
            Migration(
                version=version, name=name, path=path, statements=tuple(statements)
            )
        )
    return migrations


@dataclass(frozen=True)
class AppliedMigration:
    """One row of ``schema_migrations``."""

    version: str
    name: str
    kind: str
    checksum: str


@dataclass
class MigrateResult:
    """What a migrate run did."""

    database: str
    applied: list[str] = field(default_factory=list)
    already: list[str] = field(default_factory=list)


def ensure_database(client: ChClient, database: str) -> None:
    """Create ``database`` when it is missing."""
    client.command(f"CREATE DATABASE IF NOT EXISTS {quote_ident(database)}")


def ensure_migrations_table(client: ChClient, database: str) -> None:
    """Create ``schema_migrations`` in ``database`` when it is missing."""
    statement = SCHEMA_MIGRATIONS_DDL.replace(
        f"EXISTS {MIGRATIONS_TABLE}",
        f"EXISTS {quote_ident(database)}.{quote_ident(MIGRATIONS_TABLE)}",
        1,
    )
    client.command(statement)


def applied_migrations(
    client: ChClient, database: str, kind: str = KIND_DDL
) -> dict[str, AppliedMigration]:
    """Return the recorded migrations of ``kind`` keyed by version."""
    table = f"{quote_ident(database)}.{quote_ident(MIGRATIONS_TABLE)}"
    rows = client.query(
        "SELECT version, name, kind, checksum FROM "  # nosec B608
        f"{table} FINAL WHERE kind = {{kind:String}} ORDER BY version",
        parameters={"kind": kind},
    ).result_rows
    return {
        str(row[0]): AppliedMigration(
            version=str(row[0]),
            name=str(row[1]),
            kind=str(row[2]),
            checksum=str(row[3]),
        )
        for row in rows
    }


def record_migration(  # pylint: disable=too-many-arguments
    client: ChClient,
    database: str,
    *,
    version: str,
    name: str,
    kind: str,
    checksum: str,
    statements: int,
    duration_ms: int,
) -> None:
    """Insert one ``schema_migrations`` row."""
    quote_ident(database)
    client.insert(
        MIGRATIONS_TABLE,
        [[version, name, kind, checksum, statements, duration_ms, datetime.now(UTC)]],
        database=database,
        column_names=[
            "version",
            "name",
            "kind",
            "checksum",
            "statements",
            "duration_ms",
            "applied_at",
        ],
    )


def check_applied(
    migrations: Sequence[Migration], applied: dict[str, AppliedMigration]
) -> None:
    """Refuse a run when an applied migration changed or disappeared.

    Forward-only: a change to the schema is a new migration file, never an
    edit of one that has run.
    """
    known = {migration.version: migration for migration in migrations}
    for version, row in sorted(applied.items()):
        migration = known.get(version)
        if migration is None:
            raise StoreError(
                f"migration {version}_{row.name} is recorded as applied but its "
                "file is missing; this store is newer than this release"
            )
        if migration.checksum != row.checksum:
            raise StoreError(
                f"migration {migration.path.name} changed after it was applied; "
                "add a new migration instead of editing an applied one"
            )


def pending(
    migrations: Sequence[Migration], applied: dict[str, AppliedMigration]
) -> list[Migration]:
    """Return the migrations that have not run yet, in version order."""
    return [migration for migration in migrations if migration.version not in applied]


def apply_migration(
    client: ChClient,
    database: str,
    migration: Migration,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Run one migration's statements, then record it."""
    started = clock()
    for index, statement in enumerate(migration.statements, start=1):
        try:
            client.command(statement)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            raise StoreError(
                f"migration {migration.path.name} failed at statement {index}: {exc}"
            ) from exc
    record_migration(
        client,
        database,
        version=migration.version,
        name=migration.name,
        kind=KIND_DDL,
        checksum=migration.checksum,
        statements=len(migration.statements),
        duration_ms=int((clock() - started) * 1000),
    )
    LOG.info("applied migration %s", migration.path.name)


def migrate(
    client: ChClient,
    database: str,
    ddl_dir: Path | None = None,
    *,
    up_to: str | None = None,
) -> MigrateResult:
    """Apply every pending migration (up to version ``up_to``) to ``database``.

    ``client`` must be bound to ``database`` (the DDL names tables unqualified).
    The run stops at the first failure and raises :class:`StoreError`.
    """
    ensure_migrations_table(client, database)
    migrations = load_migrations(ddl_dir)
    applied = applied_migrations(client, database)
    check_applied(migrations, applied)
    result = MigrateResult(database=database, already=sorted(applied))
    for migration in pending(migrations, applied):
        if up_to is not None and migration.version > up_to:
            break
        apply_migration(client, database, migration)
        result.applied.append(migration.version)
    return result
