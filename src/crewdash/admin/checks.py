"""``crewdash-svc admin checks``: the preflight checks that run inside Docker.

The setup script runs this task once the data home exists and the app image is
built, with only the data home mounted, as the services' UID and GID:

* ``data_home_writable``: a file can be created, written, and removed in the
  data home by the UID the services will run as (on Linux, a data home owned
  by another user fails here, before anything is rendered);
* ``data_home_free``: free space on the data home's file system;
* ``docker_free``: free space where Docker keeps images and named volumes, read
  from the container's own root file system, which lives there.

The thresholds are design defaults (unverified). Exit 0 when every check passes, 3 otherwise (the setup
scripts' preflight exit code).
"""

from __future__ import annotations

import argparse
import os
import shutil
import tempfile
from pathlib import Path
from typing import Final

from crewdash.admin.common import Check, data_home_from_env, report
from crewdash.intake.seams import SubParsers

GIB: Final[int] = 1024**3
MIN_DATA_HOME_FREE_BYTES: Final[int] = 2 * GIB
MIN_DOCKER_FREE_BYTES: Final[int] = 10 * GIB
EXIT_PREFLIGHT: Final[int] = 3


def check_writable(home: Path) -> Check:
    """Create, write, and remove a probe file in ``home``."""
    try:
        descriptor, name = tempfile.mkstemp(prefix=".crewdash-probe.", dir=home)
        try:
            os.write(descriptor, b"probe")
        finally:
            os.close(descriptor)
        Path(name).unlink()
    except OSError as exc:
        return Check(
            "data_home_writable",
            "fail",
            f"UID {os.getuid()} cannot write to the data home ({exc.strerror}); make "
            "the data home owned by the user who runs crewdash and re-run install",
        )
    return Check("data_home_writable", "ok", f"writable by UID {os.getuid()}")


def check_free(name: str, path: Path, minimum: int, fix: str) -> Check:
    """Compare the free space under ``path`` with ``minimum`` bytes."""
    try:
        free = shutil.disk_usage(path).free
    except OSError as exc:
        return Check(name, "fail", f"cannot read free space: {exc.strerror}")
    have = f"{free / GIB:.1f} GiB free"
    if free < minimum:
        return Check(name, "fail", f"{have}, need {minimum // GIB} GiB; {fix}")
    return Check(name, "ok", have)


def run_checks(home: Path, docker_root: Path = Path("/")) -> list[Check]:
    """Return every in-container preflight check."""
    return [
        check_writable(home),
        check_free(
            "data_home_free",
            home,
            MIN_DATA_HOME_FREE_BYTES,
            "free space on the disk that holds the data home, or pass --data-home",
        ),
        check_free(
            "docker_free",
            docker_root,
            MIN_DOCKER_FREE_BYTES,
            "free space for Docker's images and volumes (Docker Desktop: "
            "Settings > Resources > Disk usage limit; Docker Engine: the "
            "data-root file system)",
        ),
    ]


def run(args: argparse.Namespace) -> int:
    """Run ``admin checks``; return 0 or the preflight exit code."""
    home = Path(args.data_home)
    if not home.is_dir():
        checks = [Check("data_home_mounted", "fail", f"{home} is not mounted")]
    else:
        checks = run_checks(home)
    ok = report("checks", checks, as_json=args.json)
    return 0 if ok else EXIT_PREFLIGHT


def register(tasks: SubParsers[argparse.ArgumentParser]) -> None:
    """Add the ``checks`` task."""
    parser = tasks.add_parser(
        "checks",
        help="in-container preflight: free disk, writable data home",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--data-home", default=str(data_home_from_env()), metavar="DIR")
    parser.set_defaults(func=run)
