"""ClickHouse connection helpers for every crew-dash service.

The store is reachable on the internal backend network only, over ClickHouse's
HTTP interface (``StoreSettings.http_port``). Each database user's password is
the Compose secret file ``<secrets_dir>/<user>``; the one-shot ``admin``
container, which declares no Compose secrets, reads the same file from
``<data home>/compose/secrets/<user>`` instead.

``clickhouse_connect`` is imported inside :func:`connect`, so importing this
module needs only the standard library and the settings model.
"""

from __future__ import annotations

import importlib
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final, Literal
from urllib.parse import unquote, urlsplit

from crewdash.config import Settings

LOG = logging.getLogger(__name__)

CLIENT_MODULE: Final[str] = "clickhouse_connect"
HTTP_DEFAULT_PORT: Final[int] = 8123
COMPOSE_SECRETS_SUBDIR: Final[tuple[str, ...]] = ("compose", "secrets")
_IDENTIFIER: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")

Role = Literal["writer", "reader", "ack"]
ChClient = Any
"""A ``clickhouse_connect`` client; typed loosely because the driver is optional."""


class StoreError(RuntimeError):
    """Raised when the store cannot be reached or a store task fails."""


def quote_ident(name: str) -> str:
    """Return ``name`` back-quoted after checking it is a plain identifier.

    Every table and database name interpolated into SQL passes through here,
    so no value from outside the code can reach a statement as SQL.
    """
    if not _IDENTIFIER.match(name):
        raise StoreError(f"unsafe identifier: {name!r}")
    return f"`{name}`"


@dataclass(frozen=True)
class StoreTarget:
    """Where and as whom to connect."""

    host: str
    port: int
    username: str
    password: str = ""
    database: str = ""
    secure: bool = False

    def with_database(self, database: str) -> StoreTarget:
        """Return the same target bound to another database."""
        return replace(self, database=database)


def target_from_url(url: str, database: str = "") -> StoreTarget:
    """Build a target from an ``http(s)://user:password@host:port`` URL."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise StoreError("the store URL must be an http(s) URL with a host")
    return StoreTarget(
        host=parts.hostname,
        port=parts.port or HTTP_DEFAULT_PORT,
        username=unquote(parts.username or "default"),
        password=unquote(parts.password or ""),
        database=database,
        secure=parts.scheme == "https",
    )


def user_for_role(settings: Settings, role: Role) -> str:
    """Return the database user name that serves ``role``."""
    users = {
        "writer": settings.store.writer_user,
        "reader": settings.store.reader_user,
        "ack": settings.store.ack_user,
    }
    return users[role]


def password_file(settings: Settings, user: str) -> Path:
    """Return the first existing secret file for ``user``.

    ``<secrets_dir>/<user>`` (Compose secrets) wins over
    ``<data home>/compose/secrets/<user>`` (the admin container's view).
    """
    candidates = (
        Path(settings.store.secrets_dir) / user,
        settings.data_home.joinpath(*COMPOSE_SECRETS_SUBDIR, user),
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    tried = ", ".join(str(item) for item in candidates)
    raise StoreError(f"no password file for database user {user} (tried {tried})")


def read_password(path: Path) -> str:
    """Return a password file's content without its trailing newline."""
    try:
        return path.read_text(encoding="utf-8").rstrip("\r\n")
    except OSError as exc:
        raise StoreError(f"cannot read password file {path}: {exc}") from exc


def target_from_settings(settings: Settings, role: Role = "writer") -> StoreTarget:
    """Return the target for ``role`` from the settings and its secret file."""
    user = user_for_role(settings, role)
    return StoreTarget(
        host=settings.store.host,
        port=settings.store.http_port,
        username=user,
        password=read_password(password_file(settings, user)),
        database=settings.store.database,
    )


def connect(target: StoreTarget, *, use_database: bool = True) -> ChClient:
    """Open a ``clickhouse_connect`` HTTP client for ``target``.

    With ``use_database`` false the client stays on the user's default
    database, which is how ``migrate`` connects before its database exists.
    """
    driver = importlib.import_module(CLIENT_MODULE)
    kwargs: dict[str, Any] = {
        "host": target.host,
        "port": target.port,
        "username": target.username,
        "password": target.password,
        "secure": target.secure,
    }
    if use_database and target.database:
        kwargs["database"] = target.database
    try:
        return driver.get_client(**kwargs)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        raise StoreError(
            f"cannot connect to ClickHouse at {target.host}:{target.port} "
            f"as {target.username}: {exc}"
        ) from exc


def connect_with_retry(
    target: StoreTarget,
    *,
    use_database: bool = True,
    attempts: int = 30,
    delay_seconds: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
) -> ChClient:
    """Connect, retrying while the server starts; raise after ``attempts``."""
    last: StoreError | None = None
    for attempt in range(1, max(attempts, 1) + 1):
        try:
            return connect(target, use_database=use_database)
        except StoreError as exc:
            last = exc
            LOG.warning(
                "store not ready (attempt %d of %d): %s", attempt, attempts, exc
            )
            if attempt < attempts:
                sleep(delay_seconds)
    assert last is not None  # nosec B101 - the loop ran at least once
    raise last


def scalar(client: ChClient, sql: str, parameters: dict[str, Any] | None = None) -> Any:
    """Return the first column of the first row of a query, or None."""
    rows = client.query(sql, parameters=parameters or {}).result_rows
    return rows[0][0] if rows else None


def table_names(client: ChClient, database: str) -> list[str]:
    """Return the names of every table and view in ``database``, sorted."""
    rows = client.query(
        "SELECT name FROM system.tables WHERE database = {db:String} ORDER BY name",
        parameters={"db": database},
    ).result_rows
    return [str(row[0]) for row in rows]


def database_exists(client: ChClient, database: str) -> bool:
    """Return whether ``database`` exists on the server."""
    found = scalar(
        client,
        "SELECT count() FROM system.databases WHERE name = {db:String}",
        {"db": database},
    )
    return bool(found)
