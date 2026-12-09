"""Audit archive format shared by the sealer and the offline verifier.

Layout under ``<data home>/audit/`` (Conventions):

* ``YYYY/MM/DD.ndjson``: the day's segment, one sealed record per line; a
  closed day is compressed to ``DD.ndjson.zst``;
* ``YYYY/MM/DD.ckpt.json``: the day's checkpoint (canonical JSON and a
  newline);
* ``YYYY/MM/DD.sig``: the base64 Ed25519 signature over the checkpoint's bytes.

A record is canonical JSON (sorted keys, no spaces, UTF-8) with ``seq``,
``sealed_at``, ``source``, ``file``, ``file_key``, ``offset``, ``end``,
``line_sha256``, ``line`` (or ``line_b64`` when the line is not UTF-8),
``prev``, and ``hash``. ``hash`` is the SHA-256 of the canonical record
without ``hash``, and ``prev`` is the previous record's ``hash`` (64 zeros
before the first record), so the chain runs across days.

The signing key is ``<data home>/keys/audit_ed25519.pem`` (PKCS#8 PEM, mode
0600) and the verifying key ``audit_ed25519.pub.pem`` (SubjectPublicKeyInfo
PEM). :func:`generate_keypair` writes both when they are absent.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Final

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

GENESIS: Final[str] = "0" * 64
FORMAT_VERSION: Final[int] = 1
PRIVATE_KEY_FILE: Final[str] = "audit_ed25519.pem"
PUBLIC_KEY_FILE: Final[str] = "audit_ed25519.pub.pem"
SEGMENT_SUFFIX: Final[str] = ".ndjson"
COMPRESSED_SUFFIX: Final[str] = ".ndjson.zst"
CHECKPOINT_SUFFIX: Final[str] = ".ckpt.json"
SIGNATURE_SUFFIX: Final[str] = ".sig"
KEY_ID_CHARS: Final[int] = 16


class AuditError(RuntimeError):
    """Raised when the archive or a key cannot be read or written."""


def canonical(value: Any) -> bytes:
    """Return the canonical JSON bytes the chain hashes and signs."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    """Return the SHA-256 hex digest of ``data``."""
    return hashlib.sha256(data).hexdigest()


def record_hash(record: dict[str, Any]) -> str:
    """Return the hash of a record: SHA-256 of its canonical form without ``hash``."""
    body = {key: value for key, value in record.items() if key != "hash"}
    return sha256_hex(canonical(body))


NOT_JSON: Final[object] = object()
"""What ``segment_values`` yields for a line that does not parse as JSON."""


def segment_values(data: bytes) -> Iterator[tuple[int, object]]:
    """Yield (line number, parsed JSON value) for each non-empty segment line.

    Line numbers count every line from 1, empty ones included; a line that is
    not JSON yields ``NOT_JSON`` as its value.
    """
    for number, line in enumerate(data.split(b"\n"), start=1):
        if not line:
            continue
        try:
            value: object = json.loads(line)
        except ValueError:
            value = NOT_JSON
        yield number, value


@dataclass(frozen=True)
class DayPaths:
    """The files of one day's segment."""

    segment: Path
    compressed: Path
    checkpoint: Path
    signature: Path


def day_paths(audit_dir: Path, day: date) -> DayPaths:
    """Return the paths of ``day``'s segment, checkpoint, and signature."""
    folder = audit_dir / f"{day.year:04d}" / f"{day.month:02d}"
    stem = f"{day.day:02d}"
    return DayPaths(
        segment=folder / f"{stem}{SEGMENT_SUFFIX}",
        compressed=folder / f"{stem}{COMPRESSED_SUFFIX}",
        checkpoint=folder / f"{stem}{CHECKPOINT_SUFFIX}",
        signature=folder / f"{stem}{SIGNATURE_SUFFIX}",
    )


def sealed_days(audit_dir: Path) -> list[date]:
    """Return every day that has a segment or a checkpoint, oldest first."""
    days: set[date] = set()
    if not audit_dir.is_dir():
        return []
    for path in audit_dir.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/[0-9][0-9].*"):
        if not path.name.endswith(
            (SEGMENT_SUFFIX, COMPRESSED_SUFFIX, CHECKPOINT_SUFFIX)
        ):
            continue
        year, month = int(path.parent.parent.name), int(path.parent.name)
        try:
            days.add(date(year, month, int(path.name[:2])))
        except ValueError:
            continue
    return sorted(days)


def key_id(public_key: Ed25519PublicKey) -> str:
    """Return the first 16 hex characters of SHA-256 over the raw public key."""
    raw = public_key.public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )
    return sha256_hex(raw)[:KEY_ID_CHARS]


def load_private_key(path: Path) -> Ed25519PrivateKey:
    """Load the Ed25519 signing key (unencrypted PKCS#8 PEM)."""
    try:
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    except (OSError, ValueError, TypeError) as exc:
        raise AuditError(f"cannot load the audit signing key {path}: {exc}") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise AuditError(f"{path} is not an Ed25519 private key")
    return key


def load_public_key(path: Path) -> Ed25519PublicKey:
    """Load the Ed25519 verifying key (SubjectPublicKeyInfo PEM)."""
    try:
        key = serialization.load_pem_public_key(path.read_bytes())
    except (OSError, ValueError, TypeError) as exc:
        raise AuditError(f"cannot load the audit public key {path}: {exc}") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise AuditError(f"{path} is not an Ed25519 public key")
    return key


def generate_keypair(keys_dir: Path) -> tuple[Path, Path]:
    """Write the audit key pair into ``keys_dir`` unless it exists already.

    The private key is created with mode 0600 and never overwritten; the
    public key is (re)written from it when missing.
    """
    keys_dir.mkdir(parents=True, exist_ok=True)
    private_path = keys_dir / PRIVATE_KEY_FILE
    public_path = keys_dir / PUBLIC_KEY_FILE
    if private_path.exists():
        private_key = load_private_key(private_path)
    else:
        private_key = Ed25519PrivateKey.generate()
        pem = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        descriptor = os.open(private_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(pem)
    if not public_path.exists():
        public_path.write_bytes(
            private_key.public_key().public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
        )
    return private_path, public_path


def sign(private_key: Ed25519PrivateKey, data: bytes) -> bytes:
    """Return the signature file content (base64 and a newline) for ``data``."""
    return base64.b64encode(private_key.sign(data)) + b"\n"


def decode_signature(content: bytes) -> bytes:
    """Return the raw signature from a signature file's content."""
    try:
        return base64.b64decode(content.strip(), validate=True)
    except ValueError as exc:
        raise AuditError(f"signature is not base64: {exc}") from exc


def write_atomic(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` through a synced temporary file and a rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    with temporary.open("wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)
