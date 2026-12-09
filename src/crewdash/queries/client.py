"""ClickHouse connections for the query module.

Reads run as ``Settings.store.reader_user`` (read-only); the acknowledge write
runs as ``Settings.store.ack_user`` (SELECT and INSERT on ``detections`` only).
Each password is the Compose secret file ``<secrets_dir>/<user>``. Connections
are opened lazily, so a service starts while the store is still coming up, and
a failed connection is retried on the next call.
"""

from __future__ import annotations

import importlib
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from crewdash.config import Settings

DRIVER_MODULE: Final[str] = "clickhouse_connect"
DRIVER_EXCEPTIONS_MODULE: Final[str] = "clickhouse_connect.driver.exceptions"


class StoreUnavailable(RuntimeError):
    """The store could not be reached; the API answers 503."""


def read_secret(secrets_dir: str, user: str) -> str:
    """Return the password in ``<secrets_dir>/<user>`` ('' when the file is absent)."""
    path = Path(secrets_dir) / user
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""


def connection_errors() -> tuple[type[BaseException], ...]:
    """Return the exception types that mean the store is unreachable."""
    try:
        module = importlib.import_module(DRIVER_EXCEPTIONS_MODULE)
    except ImportError:
        return (OSError,)
    return (getattr(module, "OperationalError"), OSError)


def client_kwargs(settings: Settings, user: str) -> dict[str, Any]:
    """Return the driver keyword arguments for one database user."""
    return {
        "host": settings.store.host,
        "port": settings.store.http_port,
        "username": user,
        "password": read_secret(settings.store.secrets_dir, user),
        "database": settings.store.database,
        # One client serves concurrent API threads, so no ClickHouse session
        # id (a shared session rejects concurrent queries). get_client takes
        # this keyword in the installed clickhouse-connect 1.10.0.
        "autogenerate_session_id": False,
    }


class LazyClient:
    """A driver client created on first use and re-created after a failed connect."""

    def __init__(self, factory: Callable[[], Any]) -> None:
        """Wrap a zero-argument factory that returns a connected driver client."""
        self._factory = factory
        self._client: Any = None
        self._lock = threading.Lock()
        self._errors = connection_errors()

    def _get(self) -> Any:
        """Return the connected client, connecting when needed."""
        with self._lock:
            if self._client is None:
                try:
                    self._client = self._factory()
                except self._errors as exc:
                    raise StoreUnavailable("cannot connect to the store") from exc
            return self._client

    def query(self, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        """Run a SELECT and return the driver's result object."""
        return self._get().query(sql, parameters=dict(parameters or {}))

    def command(self, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        """Run a statement that returns no rows."""
        return self._get().command(sql, parameters=dict(parameters or {}))

    def close(self) -> None:
        """Close the underlying client when one is open."""
        with self._lock:
            if self._client is not None:
                self._client.close()
                self._client = None


def lazy_client(settings: Settings, user: str) -> LazyClient:
    """Return a lazily connected client for ``user``."""

    def factory() -> Any:
        driver = importlib.import_module(DRIVER_MODULE)
        return driver.get_client(**client_kwargs(settings, user))

    return LazyClient(factory)
