"""The crew-dash store: ClickHouse client, migrations, rollups, retention, backup.

``register(subparsers)`` adds ``crewdash-svc migrate`` (``contracts/cli.yaml``):
it creates the database, applies the pending ``contracts/ddl`` migrations
(recorded in ``schema_migrations``), installs the rollup views (and, when a
view's definition changed, recomputes every rollup period once: "rollups
rebuilt" in its summary line), and brings the table TTLs in line with
``crewdash.yaml``. Exit status 0 on success, 1 when a migration or a store task
fails (an upgrade then restores its backup).

The submodules import ``clickhouse_connect`` only when they connect, so this
package imports with the standard library and PyYAML alone.
"""

from __future__ import annotations

import argparse
import logging
from collections.abc import Container, Iterable, Sized
from pathlib import Path
from typing import Any, Final

LOG = logging.getLogger(__name__)

EXIT_OK: Final[int] = 0
EXIT_FAILED: Final[int] = 1


def _print_status(migrations: Iterable[Any], applied: Container[str]) -> None:
    """Print every migration as ``<version> <name> applied|pending``."""
    for item in migrations:
        state = "applied" if item.version in applied else "pending"
        print(f"{item.version} {item.name} {state}")


def _summary(result: Any, rollups: tuple[Sized, bool], ttls: Sized) -> str:
    """Return the one-line report of a migrate run."""
    views, rebuilt = rollups
    rebuild = ", rollups rebuilt" if rebuilt else ""
    return (
        f"migrate: {len(result.applied)} applied, {len(result.already)} already "
        f"applied, {len(views)} views installed{rebuild}, {len(ttls)} TTLs changed"
    )


def _run_migrate(args: argparse.Namespace) -> int:
    """Handle ``crewdash-svc migrate``."""
    # pylint: disable=import-outside-toplevel
    from crewdash.config import load_settings
    from crewdash.store import client as store_client
    from crewdash.store import migrate, retention, rollup

    settings = load_settings()
    target = store_client.target_from_settings(settings, "writer")
    database = target.database
    server = store_client.connect_with_retry(target, use_database=False)
    try:
        migrate.ensure_database(server, database)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        LOG.error("cannot create database %s: %s", database, exc)
        return EXIT_FAILED
    finally:
        server.close()
    client = store_client.connect_with_retry(target)
    try:
        ddl_dir = Path(args.ddl_dir) if args.ddl_dir else None
        if args.status:
            _print_status(
                migrate.load_migrations(ddl_dir),
                migrate.applied_migrations(client, database),
            )
            return EXIT_OK
        summary = _summary(
            migrate.migrate(client, database, ddl_dir),
            rollup.sync_rollups(client, database),
            retention.apply_retention(client, database, settings),
        )
    except store_client.StoreError as exc:
        LOG.error("migrate failed: %s", exc)
        return EXIT_FAILED
    finally:
        client.close()
    print(summary)
    return EXIT_OK


def register(subparsers: Any) -> None:
    """Add ``crewdash-svc migrate`` to the service parser."""
    choices = getattr(subparsers, "choices", None) or {}
    if "migrate" in choices:
        return
    parser = subparsers.add_parser(
        "migrate",
        help="Apply forward-only migrations from contracts/ddl and record them in "
        "schema_migrations.",
    )
    parser.add_argument(
        "--ddl-dir", help="migration directory (default: contracts/ddl in the image)"
    )
    parser.add_argument(
        "--status", action="store_true", help="list migrations and exit"
    )
    parser.set_defaults(func=_run_migrate)
