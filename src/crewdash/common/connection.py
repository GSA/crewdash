"""Keyword arguments of a ClickHouse client for one database user.

The detect service and the DET-06 doctor check both connect as the writer user;
they read the password their own way and build the client from these keyword
arguments, so the connection fields are spelled out in one place.
"""

from __future__ import annotations

from typing import Any


def client_kwargs(store: Any, user: str, password: str) -> dict[str, Any]:
    """Return ``clickhouse_connect.get_client`` keywords for ``user`` on ``store``.

    ``store`` is ``Settings.store`` (host, HTTP port, and database).
    """
    return {
        "host": store.host,
        "port": store.http_port,
        "username": user,
        "password": password,
        "database": store.database,
    }
