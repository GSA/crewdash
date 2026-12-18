"""Client tokens: who may upload run ledgers and claims to the hook intake.

A client-only install (``setup.sh install --client <host> --token-file F``)
runs on a machine whose files the stack cannot read. With a token it sends
its run ledgers and claims to the intake (``POST /v1/runs/ledger`` and
``/v1/runs/claim``), which writes them under ``spool/uploads/`` for ingest.

Each token is scoped: the intake files a client's runs under the token's
``scope`` (the project name ingest reports), never under a folder the client
names, so a client can write only its own runs.

The registry is ``<data home>/tokens/client_tokens.json``, written by
``crewdash-svc admin client-token`` and mounted read-only into the intake. It
holds only SHA-256 digests; the token itself is shown once, when it is made.
Uploads are off while no unrevoked token exists.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

TOKENS_DIR: Final[str] = "tokens"
"""The registry's folder under the data home (mounted read-only into intake)."""
REGISTRY_FILE: Final[str] = "client_tokens.json"
SCHEMA_VERSION: Final[int] = 1
TOKEN_PREFIX: Final[str] = "cdt_"
NAME: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
"""A token's name: lowercase letters, digits, _ and -, at most 63 characters."""
SCOPE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
"""A scope: one folder name (no separators, no leading dot)."""
TOKEN: Final[re.Pattern[str]] = re.compile(r"^cdt_[A-Za-z0-9_-]{32,128}$")


class TokenError(ValueError):
    """A registry change that cannot be made (bad name, duplicate, unknown)."""


@dataclass(frozen=True)
class ClientToken:
    """One registry entry."""

    name: str
    scope: str
    sha256: str
    created_at: str
    revoked_at: str | None = None

    @property
    def active(self) -> bool:
        """Whether the token is still accepted."""
        return self.revoked_at is None

    def to_json(self) -> dict[str, Any]:
        """Return the registry form of the entry."""
        return {
            "name": self.name,
            "scope": self.scope,
            "sha256": self.sha256,
            "created_at": self.created_at,
            "revoked_at": self.revoked_at,
        }


def registry_path(data_home: Path) -> Path:
    """Return the registry file under ``data_home``."""
    return data_home / TOKENS_DIR / REGISTRY_FILE


def digest(token: str) -> str:
    """Return the hex SHA-256 of a token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _entry(raw: object) -> ClientToken | None:
    if not isinstance(raw, dict):
        return None
    name, scope, sha, created = (
        raw.get("name"),
        raw.get("scope"),
        raw.get("sha256"),
        raw.get("created_at"),
    )
    revoked = raw.get("revoked_at")
    if not (
        isinstance(name, str)
        and NAME.match(name)
        and isinstance(scope, str)
        and SCOPE.match(scope)
        and isinstance(sha, str)
        and re.fullmatch(r"[0-9a-f]{64}", sha)
        and isinstance(created, str)
        and (revoked is None or isinstance(revoked, str))
    ):
        return None
    return ClientToken(name, scope, sha, created, revoked)


def load(path: Path) -> list[ClientToken]:
    """Return the registry's valid entries ([] when the file is missing or bad)."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(document, dict) or document.get("schema_version") != SCHEMA_VERSION:
        return []
    entries = document.get("tokens")
    if not isinstance(entries, list):
        return []
    return [entry for entry in map(_entry, entries) if entry is not None]


def save(path: Path, tokens: list[ClientToken]) -> None:
    """Write the registry whole (0600), then rename it into place."""
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "schema_version": SCHEMA_VERSION,
        "tokens": [token.to_json() for token in tokens],
    }
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(document, handle, indent=2)
        handle.write("\n")
    os.replace(temporary, path)


def issue(path: Path, name: str, scope: str | None = None) -> tuple[str, ClientToken]:
    """Add a token; return (the token, its entry). The token is not stored."""
    if not NAME.match(name):
        raise TokenError("name: use lowercase letters, digits, _ and -, at most 63 characters")
    scope = scope or name
    if not SCOPE.match(scope):
        raise TokenError("scope: one folder name of letters, digits, . _ and -")
    tokens = load(path)
    if any(token.name == name for token in tokens):
        raise TokenError(f"a token named {name} exists (revoke it, or pick another name)")
    if any(token.scope == scope and token.active for token in tokens):
        raise TokenError(f"an active token already owns the scope {scope}")
    secret = TOKEN_PREFIX + secrets.token_urlsafe(32)
    entry = ClientToken(
        name=name,
        scope=scope,
        sha256=digest(secret),
        created_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    save(path, [*tokens, entry])
    return secret, entry


def revoke(path: Path, name: str) -> ClientToken:
    """Mark a token revoked; return its entry."""
    tokens = load(path)
    for index, token in enumerate(tokens):
        if token.name == name:
            if not token.active:
                return token
            revoked = ClientToken(
                token.name,
                token.scope,
                token.sha256,
                token.created_at,
                datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            )
            tokens[index] = revoked
            save(path, tokens)
            return revoked
    raise TokenError(f"no token named {name}")


class TokenRegistry:
    """The intake's read-only view, reloaded when the file changes."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._stamp: tuple[int, int] | None = None
        self._active: list[ClientToken] = []

    def _refresh(self) -> None:
        try:
            info = self._path.stat()
        except OSError:
            self._stamp, self._active = None, []
            return
        stamp = (info.st_mtime_ns, info.st_size)
        if stamp != self._stamp:
            self._stamp = stamp
            self._active = [token for token in load(self._path) if token.active]

    @property
    def enabled(self) -> bool:
        """Whether uploads are on: at least one active token."""
        self._refresh()
        return bool(self._active)

    def authenticate(self, authorization: str | None) -> ClientToken | None:
        """Return the active token a ``Bearer`` header carries, or None."""
        if not authorization:
            return None
        scheme, _, value = authorization.partition(" ")
        value = value.strip()
        if scheme.lower() != "bearer" or not TOKEN.match(value):
            return None
        self._refresh()
        candidate = digest(value)
        found = None
        for token in self._active:
            # Compare every entry, so the time taken does not tell which matched.
            if hmac.compare_digest(token.sha256, candidate):
                found = token
        return found
