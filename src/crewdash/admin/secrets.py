"""``crewdash-svc admin secrets``: generate what the stack needs, once.

* ClickHouse passwords, one Compose secret file per database user under
  ``compose/secrets/`` (0600): letters and digits only, no trailing newline, as
  ``docker/compose.yaml`` and the ClickHouse users file expect.
* The Ed25519 audit signing key under ``keys/``: the private key as
  unencrypted PKCS#8 PEM (0600) and its public half as SubjectPublicKeyInfo PEM
  (0644), which the operator may copy off the machine for offline
  verification.

Existing files are kept, never rotated; a malformed password file is an error,
not something to overwrite silently.
"""

from __future__ import annotations

import argparse
import secrets
import string
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from crewdash.admin.common import (
    AdminError,
    data_home_from_env,
    ensure_dir,
    write_if_changed,
)
from crewdash.config import StoreSettings
from crewdash.intake.seams import SubParsers

PASSWORD_LENGTH: Final[int] = 32
PASSWORD_ALPHABET: Final[str] = string.ascii_letters + string.digits
SECRETS_DIR: Final[str] = "compose/secrets"
KEYS_DIR: Final[str] = "keys"
AUDIT_KEY_FILE: Final[str] = "keys/audit_ed25519.pem"
"""The audit signing key, relative to the data home (the sealer reads it)."""
AUDIT_PUBLIC_KEY_FILE: Final[str] = "keys/audit_ed25519.pub.pem"
"""Its public half, for ``crewdash audit verify`` and off-machine copies."""


def database_users(store: StoreSettings | None = None) -> tuple[str, ...]:
    """Return the database users that get a password file."""
    store = store or StoreSettings()
    return (store.writer_user, store.reader_user, store.ack_user)


def new_password() -> str:
    """Return a fresh password of letters and digits."""
    return "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(PASSWORD_LENGTH))


def valid_password(text: str) -> bool:
    """Return whether ``text`` is a usable password file body."""
    return bool(text) and all(char in PASSWORD_ALPHABET for char in text)


@dataclass
class SecretsResult:
    """What ``secrets`` created and kept, as data-home-relative paths."""

    created: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)


def _passwords(home: Path, result: SecretsResult) -> None:
    """Create each missing password file; validate the existing ones."""
    ensure_dir(home / SECRETS_DIR, 0o700)
    for user in database_users():
        relative = f"{SECRETS_DIR}/{user}"
        path = home / relative
        if path.is_file():
            if not valid_password(path.read_text(encoding="ascii", errors="replace")):
                raise AdminError(
                    f"{relative} is not a single line of letters and digits; "
                    "fix or remove it, then re-run install"
                )
            write_if_changed(path, path.read_bytes(), 0o600)
            result.kept.append(relative)
            continue
        write_if_changed(path, new_password().encode("ascii"), 0o600)
        result.created.append(relative)


def _audit_key(home: Path, result: SecretsResult) -> None:
    """Create the Ed25519 key pair, or derive a missing public half."""
    # pylint: disable=import-outside-toplevel
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    ensure_dir(home / KEYS_DIR, 0o700)
    private_path = home / AUDIT_KEY_FILE
    if private_path.is_file():
        loaded = serialization.load_pem_private_key(
            private_path.read_bytes(), password=None
        )
        if not isinstance(loaded, Ed25519PrivateKey):
            raise AdminError(f"{AUDIT_KEY_FILE} is not an Ed25519 private key")
        key = loaded
        write_if_changed(private_path, private_path.read_bytes(), 0o600)
        result.kept.append(AUDIT_KEY_FILE)
    else:
        key = Ed25519PrivateKey.generate()
        pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        write_if_changed(private_path, pem, 0o600)
        result.created.append(AUDIT_KEY_FILE)
    public = key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    if write_if_changed(home / AUDIT_PUBLIC_KEY_FILE, public, 0o644):
        result.created.append(AUDIT_PUBLIC_KEY_FILE)
    else:
        result.kept.append(AUDIT_PUBLIC_KEY_FILE)


def generate(home: Path) -> SecretsResult:
    """Create every missing secret under ``home``."""
    if not home.is_dir():
        raise AdminError(f"the data home {home} is not mounted")
    result = SecretsResult()
    _passwords(home, result)
    _audit_key(home, result)
    return result


def run(args: argparse.Namespace) -> int:
    """Run ``admin secrets``; return the exit status."""
    try:
        result = generate(Path(args.data_home))
    except (AdminError, OSError, ValueError) as exc:
        print(f"secrets: {exc}", file=sys.stderr)
        return 1
    print(f"secrets: {len(result.created)} created, {len(result.kept)} kept")
    for item in result.created:
        print(f"  created {item}")
    return 0


def register(tasks: SubParsers[argparse.ArgumentParser]) -> None:
    """Add the ``secrets`` task."""
    parser = tasks.add_parser(
        "secrets",
        help="generate the ClickHouse passwords and the Ed25519 audit key if absent",
    )
    parser.add_argument("--data-home", default=str(data_home_from_env()), metavar="DIR")
    parser.set_defaults(func=run)
