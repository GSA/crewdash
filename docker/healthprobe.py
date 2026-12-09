"""Container healthcheck probe for the crew-dash app image.

Compose healthchecks run it as ``python /opt/crewdash/docker/healthprobe.py
<target> [<target> ...]``. Each target is one of:

* ``http://host:port/path``: healthy when a GET answers with status 200;
* ``tcp://host:port``: healthy when a TCP connection opens.

The exit status is 0 when every target is healthy, 1 when any is not, and 2 on
a usage error. It uses only the standard library, so the app image needs no
curl or wget, and it serves the collector too, whose image has no shell.
"""

from __future__ import annotations

import http.client
import socket
import sys
from collections.abc import Sequence
from typing import Final
from urllib.parse import SplitResult, urlsplit

TIMEOUT_SECONDS: Final[float] = 3.0
USAGE: Final[str] = (
    "usage: healthprobe.py <http://host:port/path | tcp://host:port> [...]"
)


def _address(parts: SplitResult) -> tuple[str, int] | None:
    """Return the target's host and port, or None when either is missing."""
    try:
        port = parts.port
    except ValueError:
        return None
    if parts.hostname is None or port is None:
        return None
    return parts.hostname, port


def _probe_tcp(host: str, port: int, timeout: float) -> bool:
    """Return True when a TCP connection to host:port opens."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _probe_http(host: str, port: int, path: str, timeout: float) -> bool:
    """Return True when GET path on host:port answers with status 200."""
    connection = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        connection.request("GET", path)
        return connection.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def probe(target: str, timeout: float = TIMEOUT_SECONDS) -> bool:
    """Probe one ``http://`` or ``tcp://`` target and return whether it is up."""
    parts = urlsplit(target)
    address = _address(parts)
    if address is None:
        return False
    host, port = address
    if parts.scheme == "tcp":
        return _probe_tcp(host, port, timeout)
    if parts.scheme == "http":
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
        return _probe_http(host, port, path, timeout)
    return False


def main(argv: Sequence[str] | None = None) -> int:
    """Probe every target given on the command line; return the exit status."""
    targets = list(sys.argv[1:] if argv is None else argv)
    if not targets:
        print(USAGE, file=sys.stderr)
        return 2
    failed = [target for target in targets if not probe(target)]
    for target in failed:
        print(f"unhealthy: {target}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
