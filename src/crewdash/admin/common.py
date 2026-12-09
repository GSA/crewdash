"""Helpers shared by the admin tasks: idempotent file writes and check reports.

Every write compares bytes first and replaces a file atomically only when its
content differs, so a second ``install`` with the same options changes nothing
. Modes are applied where the file system honours them; a bind mount
without Unix permissions (Docker Desktop on Windows) is reported, not fatal.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Final, Literal

DATA_HOME_ENV: Final[str] = "CREWDASH_HOME"
DEFAULT_CONTAINER_DATA_HOME: Final[str] = "/data"

Status = Literal["ok", "warn", "fail"]


class AdminError(RuntimeError):
    """A task cannot finish; the message says what failed and how to fix it."""


@dataclass(frozen=True)
class Check:
    """One diagnostic result."""

    name: str
    status: Status
    detail: str


def data_home_from_env() -> Path:
    """Return the data home inside the admin container (``$CREWDASH_HOME``)."""
    return Path(os.environ.get(DATA_HOME_ENV) or DEFAULT_CONTAINER_DATA_HOME)


def _apply_mode(path: Path, mode: int) -> None:
    """Set ``mode`` on ``path`` when it differs; warn when the mount refuses."""
    try:
        if (path.stat().st_mode & 0o777) != mode:
            os.chmod(path, mode)
    except OSError as exc:
        print(f"warning: cannot set mode {mode:o} on {path}: {exc}", file=sys.stderr)


def ensure_dir(path: Path, mode: int) -> bool:
    """Create ``path`` (and parents) with ``mode``; return True when created."""
    created = not path.is_dir()
    if created:
        path.mkdir(parents=True, exist_ok=True)
    _apply_mode(path, mode)
    return created


def write_if_changed(path: Path, data: bytes, mode: int) -> bool:
    """Write ``data`` to ``path`` atomically unless it already holds it.

    Returns True when the file was created or its content changed.
    """
    try:
        if path.read_bytes() == data:
            _apply_mode(path, mode)
            return False
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temp = Path(temp_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
        _apply_mode(temp, mode)
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return True


def report(
    title: str, checks: Sequence[Check], *, as_json: bool, extra: Iterable[str] = ()
) -> bool:
    """Print ``checks`` as text lines or one JSON document; return True if none fail."""
    ok = all(check.status != "fail" for check in checks)
    if as_json:
        document = {"ok": ok, "checks": [asdict(check) for check in checks]}
        print(json.dumps(document, indent=2, sort_keys=False))
        return ok
    print(f"{title}: {'ok' if ok else 'problems found'}")
    for check in checks:
        print(f"  [{check.status}] {check.name}: {check.detail}")
    for line in extra:
        print(line)
    return ok
