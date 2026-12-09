"""Offline verifier of the audit archive (``crewdash-svc admin audit-verify``).

Needs only the archive and the public key. For every sealed day, oldest
first, it checks:

* the checkpoint's Ed25519 signature and its key id;
* the segment's SHA-256 over the bytes the checkpoint covers, so any altered,
  added, or removed byte in a segment fails;
* every record's hash, its ``prev`` link to the record before it (across
  days), and the record count and chain ends the checkpoint states;
* each checkpoint's link to the previous day's checkpoint.

Records appended after the open day's last checkpoint are reported as an
unsigned tail and verified by the chain alone; a closed day may have none.
Deleting the newest days cannot be detected without an external anchor (for
example the backup copy of the archive).

Exit status: 0 verified, 10 verification failed, 1 the archive or key could
not be read (``contracts/cli.yaml`` exit codes).
"""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Final

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from crewdash.audit.chain import (
    GENESIS,
    NOT_JSON,
    PUBLIC_KEY_FILE,
    AuditError,
    day_paths,
    decode_signature,
    key_id,
    load_public_key,
    record_hash,
    sealed_days,
    segment_values,
    sha256_hex,
)
from crewdash.audit.seal import read_segment_bytes

EXIT_OK: Final[int] = 0
EXIT_UNREADABLE: Final[int] = 1
EXIT_FAILED: Final[int] = 10


@dataclass
class VerifyReport:
    """The outcome of verifying one archive."""

    days: int = 0
    records: int = 0
    unsigned_tail: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True when no check failed."""
        return not self.errors


@dataclass
class _Cursor:
    """The chain position carried from one record (and day) to the next."""

    seq: int = 0
    last_hash: str = GENESIS
    checkpoint_sha256: str = ""


def _check_checkpoint(
    day: date, audit_dir: Path, public_key: Ed25519PublicKey, report: VerifyReport
) -> tuple[dict[str, Any], str] | None:
    """Verify one checkpoint's signature; return it and its SHA-256."""
    paths = day_paths(audit_dir, day)
    label = day.isoformat()
    if not paths.checkpoint.is_file() or not paths.signature.is_file():
        report.errors.append(f"{label}: checkpoint or signature missing")
        return None
    body = paths.checkpoint.read_bytes()
    try:
        public_key.verify(decode_signature(paths.signature.read_bytes()), body)
    except (InvalidSignature, AuditError):
        report.errors.append(f"{label}: checkpoint signature does not verify")
        return None
    try:
        checkpoint = json.loads(body)
    except ValueError:
        report.errors.append(f"{label}: checkpoint is not JSON")
        return None
    if not isinstance(checkpoint, dict):
        report.errors.append(f"{label}: checkpoint is not an object")
        return None
    if checkpoint.get("key_id") != key_id(public_key):
        report.errors.append(f"{label}: checkpoint signed by another key")
    if checkpoint.get("date") != label:
        report.errors.append(f"{label}: checkpoint names another day")
    return checkpoint, sha256_hex(body)


def _check_records(
    label: str, data: bytes, cursor: _Cursor, report: VerifyReport
) -> list[dict[str, Any]]:
    """Verify the chain of one segment's records; return them in order."""
    records: list[dict[str, Any]] = []
    for number, record in segment_values(data):
        if record is NOT_JSON:
            report.errors.append(f"{label}: line {number} is not JSON")
            return records
        if not isinstance(record, dict):
            report.errors.append(f"{label}: line {number} is not an object")
            return records
        where = f"{label}: line {number}"
        if record.get("seq") != cursor.seq + 1:
            report.errors.append(f"{where} breaks the sequence")
        if record.get("prev") != cursor.last_hash:
            report.errors.append(f"{where} does not link to the record before it")
        if record.get("hash") != record_hash(record):
            report.errors.append(f"{where} was altered (hash mismatch)")
        cursor.seq = int(record.get("seq", cursor.seq + 1))
        cursor.last_hash = str(record.get("hash", ""))
        records.append(record)
    return records


def _verify_day(  # pylint: disable=too-many-locals
    day: date,
    audit_dir: Path,
    public_key: Ed25519PublicKey,
    cursor: _Cursor,
    report: VerifyReport,
) -> None:
    """Verify one day's checkpoint, segment hash, and record chain."""
    label = day.isoformat()
    paths = day_paths(audit_dir, day)
    data = read_segment_bytes(paths.segment, paths.compressed)
    first_prev = cursor.last_hash
    found = _check_checkpoint(day, audit_dir, public_key, report)
    records = _check_records(label, data, cursor, report)
    report.days += 1
    report.records += len(records)
    if found is None:
        return
    checkpoint, checkpoint_sha256 = found
    covered = int(checkpoint.get("segment_bytes", -1))
    if covered < 0 or covered > len(data):
        report.errors.append(f"{label}: segment is shorter than its checkpoint")
    elif sha256_hex(data[:covered]) != checkpoint.get("segment_sha256"):
        report.errors.append(f"{label}: segment does not match its checkpoint hash")
    counted = len(data[:covered].split(b"\n")) - 1 if covered > 0 else 0
    if checkpoint.get("records") != counted:
        report.errors.append(f"{label}: checkpoint record count does not match")
    tail = len(records) - counted
    if tail > 0:
        report.unsigned_tail += tail
        if checkpoint.get("closed") is True:
            report.errors.append(
                f"{label}: closed segment has records after its checkpoint"
            )
    if records and checkpoint.get("first_prev") != first_prev:
        report.errors.append(f"{label}: first record does not link to the previous day")
    if counted and checkpoint.get("last_hash") != records[counted - 1].get("hash"):
        report.errors.append(f"{label}: checkpoint chain end does not match")
    if checkpoint.get("prev_checkpoint_sha256", "") != cursor.checkpoint_sha256:
        report.errors.append(f"{label}: checkpoint does not link to the previous day's")
    cursor.checkpoint_sha256 = checkpoint_sha256


def verify_archive(audit_dir: Path, public_key: Ed25519PublicKey) -> VerifyReport:
    """Verify every sealed day under ``audit_dir`` and return the report."""
    report = VerifyReport()
    cursor = _Cursor()
    for day in sealed_days(audit_dir):
        _verify_day(day, audit_dir, public_key, cursor, report)
    return report


def run_verify(audit_dir: Path, public_key_path: Path) -> tuple[int, VerifyReport]:
    """Verify an archive with the key at ``public_key_path``; return the exit code."""
    try:
        public_key = load_public_key(public_key_path)
    except AuditError as exc:
        return EXIT_UNREADABLE, VerifyReport(errors=[str(exc)])
    if not audit_dir.is_dir():
        missing = VerifyReport(errors=[f"no audit archive at {audit_dir}"])
        return EXIT_UNREADABLE, missing
    report = verify_archive(audit_dir, public_key)
    return (EXIT_OK if report.ok else EXIT_FAILED), report


def _run(args: argparse.Namespace) -> int:
    """Handle ``crewdash-svc admin audit-verify``."""
    from crewdash.config import load_settings  # pylint: disable=import-outside-toplevel

    settings = load_settings()
    audit_dir = Path(args.audit_dir) if args.audit_dir else settings.data_home / "audit"
    key_path = (
        Path(args.public_key)
        if args.public_key
        else settings.data_home / "keys" / PUBLIC_KEY_FILE
    )
    code, report = run_verify(audit_dir, key_path)
    if args.json:
        print(json.dumps({"ok": report.ok, "exit_code": code, **asdict(report)}))
    else:
        for error in report.errors:
            print(f"FAIL {error}")
        verdict = "verified" if report.ok else "FAILED"
        print(
            f"audit {verdict}: {report.days} days, {report.records} records, "
            f"{report.unsigned_tail} unsigned tail records"
        )
    return code


def register(subparsers: Any) -> None:
    """Add the ``audit-verify`` admin task (idempotent)."""
    choices = getattr(subparsers, "choices", None) or {}
    if "audit-verify" in choices:
        return
    parser = subparsers.add_parser(
        "audit-verify",
        help="Verify the audit hash chain and checkpoint signatures offline.",
    )
    parser.add_argument(
        "--audit-dir", help="archive to verify (default <data home>/audit)"
    )
    parser.add_argument(
        "--public-key",
        help=f"verifying key (default <data home>/keys/{PUBLIC_KEY_FILE})",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable report")
    parser.set_defaults(func=_run)
