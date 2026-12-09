"""``crewdash-svc intake``: the hook intake service on the fixed port 8503.

The ``crewdash-hooks`` plugin posts every hook's JSON to
``http://127.0.0.1:8503/v1/hooks``. The service listens on ``bind_host`` from
the settings (Compose sets ``CREWDASH_BIND_HOST`` for it) and the fixed port,
answers each post with an empty ``200`` at once, and appends one line per hook
to ``$CREWDASH_HOME/spool/hooks/<UTC date>.jsonl`` with content replaced by
hashes and sizes (see :mod:`crewdash.intake.server`).

``register(subparsers)`` follows the ``crewdash.svc`` convention assumed by this
service: each command sets ``func``, a callable taking the parsed namespace and
returning the exit status.
"""

from __future__ import annotations

import argparse
import logging
import signal
import threading
from types import FrameType

from crewdash.intake.seams import SubParsers

__all__ = ["register", "run"]

LOG = logging.getLogger("crewdash.intake")


def register(subparsers: SubParsers[argparse.ArgumentParser]) -> None:
    """Add the ``intake`` command."""
    parser = subparsers.add_parser(
        "intake",
        help="hook intake on port 8503 (fixed)",
        description=(
            "Accept the crewdash-hooks plugin's HTTP posts, hash content in "
            "memory, and append one spool/hooks line per hook."
        ),
    )
    parser.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    """Serve until SIGTERM or SIGINT; return the exit status."""
    del args
    # Imported here so that building the svc parser stays cheap.
    # pylint: disable=import-outside-toplevel
    from crewdash.config import ConfigError, load_settings
    from crewdash.intake.server import IntakeService

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    try:
        settings = load_settings()
    except ConfigError as exc:
        LOG.error("intake: invalid settings: %s", exc)
        return 1
    service = IntakeService(settings)
    try:
        service.start()
    except OSError as exc:
        LOG.error("intake: cannot listen on %s:%s: %s", service.host, service.port, exc)
        return 1
    host, port = service.address
    LOG.info("intake: listening on %s:%s", host, port)
    stopping = threading.Event()

    def _stop(signum: int, frame: FrameType | None) -> None:
        del signum, frame
        stopping.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    stopping.wait()
    service.stop()
    LOG.info("intake: stopped")
    return 0
