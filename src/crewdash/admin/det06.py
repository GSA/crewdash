"""DET-06 as a doctor check: a non-loopback listener or egress from the pipeline.

The host script (``crewdash doctor``) collects the evidence, because only the
host sees its own sockets and only Docker can enter the containers, and writes
it into ``<data home>/logs/det06/`` before it runs ``admin doctor``:

* the host's listening TCP sockets: ``host-listeners.lsof`` (macOS,
  ``lsof -nP -iTCP -sTCP:LISTEN``), ``host-listeners.ss`` (Linux and WSL,
  ``ss -ltnH``), or ``host-listeners.txt`` (Windows, ``<address> <port>``
  lines from ``Get-NetTCPConnection -State Listen``);
* ``<service>.tcp`` for each edge container (api, ui, intake, collector):
  ``/proc/net/tcp`` and ``/proc/net/tcp6`` read in its network namespace.

This module decodes both and applies the rule: a listener on one of the
project's published ports must be on 127.0.0.1, and no edge container may hold
an ESTABLISHED or SYN_SENT connection to an address outside the private,
loopback, and link-local ranges. Findings carry addresses and ports only.
"""

from __future__ import annotations

import ipaddress
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

from crewdash.common.connection import client_kwargs

EDGE_SERVICES: Final[tuple[str, ...]] = ("api", "ui", "intake", "collector")
LISTENER_FILES: Final[tuple[str, ...]] = (
    "host-listeners.lsof",
    "host-listeners.ss",
    "host-listeners.txt",
)
TCP_STATES: Final[Mapping[str, str]] = {
    "01": "ESTABLISHED",
    "02": "SYN_SENT",
    "03": "SYN_RECV",
    "04": "FIN_WAIT1",
    "05": "FIN_WAIT2",
    "06": "TIME_WAIT",
    "07": "CLOSE",
    "08": "CLOSE_WAIT",
    "09": "LAST_ACK",
    "0A": "LISTEN",
    "0B": "CLOSING",
}
"""Socket states in /proc/net/tcp (include/net/tcp_states.h)."""
OUTBOUND_STATES: Final[frozenset[str]] = frozenset({"ESTABLISHED", "SYN_SENT"})
LOOPBACK_LISTENER: Final[str] = "127.0.0.1"
DETAIL_MAX_CHARS: Final[int] = 4000


@dataclass(frozen=True)
class Connection:
    """One row of /proc/net/tcp or /proc/net/tcp6."""

    local: str
    local_port: int
    remote: str
    remote_port: int
    state: str


@dataclass
class SelfCheck:
    """What the DET-06 self-check found."""

    findings: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)

    @property
    def status(self) -> Literal["ok", "warn", "fail"]:
        """Return ``ok``, ``warn`` (evidence missing), or ``fail`` (findings)."""
        if self.findings:
            return "fail"
        return "warn" if self.missing else "ok"


def decode_address(hex_text: str) -> str:
    """Decode a /proc/net/tcp address: 8 hex digits (IPv4) or 32 (IPv6).

    The kernel prints each 32-bit word in host byte order, which is little
    endian on amd64 and arm64. An IPv4-mapped IPv6 address is returned as the
    IPv4 address it maps.
    """
    raw = bytes.fromhex(hex_text)
    if len(raw) == 4:
        return str(ipaddress.IPv4Address(raw[::-1]))
    if len(raw) == 16:
        words = b"".join(raw[index : index + 4][::-1] for index in range(0, 16, 4))
        address = ipaddress.IPv6Address(words)
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(address)
    raise ValueError(f"not a /proc/net/tcp address: {hex_text!r}")


def parse_proc_net_tcp(text: str) -> list[Connection]:
    """Return the connections in /proc/net/tcp (and tcp6) text; skip the headers."""
    connections: list[Connection] = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 4 or not fields[0].endswith(":"):
            continue
        try:
            local_hex, local_port = fields[1].split(":")
            remote_hex, remote_port = fields[2].split(":")
            connections.append(
                Connection(
                    local=decode_address(local_hex),
                    local_port=int(local_port, 16),
                    remote=decode_address(remote_hex),
                    remote_port=int(remote_port, 16),
                    state=TCP_STATES.get(fields[3].upper(), fields[3].upper()),
                )
            )
        except ValueError:
            continue
    return connections


def is_private_address(text: str) -> bool:
    """Return whether an address stays inside the machine or its private networks.

    Private (RFC 1918, unique local), loopback, link-local, and unspecified
    addresses count; an IPv4-mapped IPv6 address is judged by its IPv4 address.
    """
    address = ipaddress.ip_address(text)
    if isinstance(address, ipaddress.IPv6Address):
        address = address.ipv4_mapped or address
    return bool(
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_unspecified
    )


def egress_findings(service: str, connections: Iterable[Connection]) -> list[str]:
    """Return one finding per outbound connection to a non-private address."""
    return [
        f"egress {service} {item.remote}:{item.remote_port} {item.state}"
        for item in connections
        if item.state in OUTBOUND_STATES and not is_private_address(item.remote)
    ]


def _split_endpoint(endpoint: str) -> tuple[str, int] | None:
    """Split ``addr:port``, ``[v6]:port``, or ``*:port``; None when unreadable."""
    address, sep, port = endpoint.rpartition(":")
    if not sep or not port.isdigit():
        return None
    address = address.strip("[]").split("%", 1)[0]
    return address, int(port)


def parse_listeners(name: str, text: str) -> list[tuple[str, int]]:
    """Return (address, port) for each listener in one host listing."""
    found: list[tuple[str, int]] = []
    for line in text.splitlines():
        fields = line.split()
        if not fields:
            continue
        if name.endswith(".lsof"):
            if fields[0] == "COMMAND" or len(fields) < 2:
                continue
            endpoint = fields[-2] if fields[-1] == "(LISTEN)" else fields[-1]
        elif name.endswith(".ss"):
            if len(fields) < 4:
                continue
            endpoint = fields[3]
        else:
            if len(fields) < 2:
                continue
            endpoint = f"{fields[0]}:{fields[1]}"
        split = _split_endpoint(endpoint)
        if split is not None:
            found.append(split)
    return found


def listener_findings(
    listeners: Iterable[tuple[str, int]], published_ports: Iterable[int]
) -> list[str]:
    """Return one finding per listener on a published port not on 127.0.0.1."""
    ports = set(published_ports)
    return sorted(
        {
            f"listener {address}:{port}"
            for address, port in listeners
            if port in ports and address != LOOPBACK_LISTENER
        }
    )


def _read(path: Path) -> str:
    """Return a file's text, or '' when the host script could not write it."""
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def self_check(evidence: Path, published_ports: Sequence[int]) -> SelfCheck:
    """Run the DET-06 rule over the evidence the host script collected."""
    result = SelfCheck()
    listings = [evidence / name for name in LISTENER_FILES]
    listing = next((path for path in listings if path.is_file()), None)
    if listing is None:
        result.missing.append("host listeners")
    else:
        listeners = parse_listeners(listing.name, _read(listing))
        result.findings += listener_findings(listeners, published_ports)
    for service in EDGE_SERVICES:
        connections = parse_proc_net_tcp(_read(evidence / f"{service}.tcp"))
        if not connections:
            result.missing.append(f"{service} TCP table")
            continue
        result.findings += egress_findings(service, connections)
    return result


def health_status(status: str) -> str:
    """Map a doctor status onto pipeline_health's vocabulary."""
    return {"ok": "ok", "warn": "warn", "fail": "error"}.get(status, "unknown")


def reading(result: SelfCheck, now: datetime | None = None) -> dict[str, Any]:
    """Return the pipeline_health row for one self-check."""
    moment = now or datetime.now(UTC)
    detail = json.dumps(
        {"findings": result.findings, "missing": result.missing},
        separators=(",", ":"),
    )[:DETAIL_MAX_CHARS]
    return {
        "component": "self_check",
        "check_name": "det06",
        "status": health_status(result.status),
        "value": float(len(result.findings)),
        "unit": "findings",
        "detail": detail,
        "observed_at": moment,
        "ingested_at": moment,
    }


def record(row: Mapping[str, Any], settings: Any) -> str | None:
    """Insert one pipeline_health row as the writer user; return the problem or None.

    ``settings`` is a ``crewdash.config.Settings``; the password is the Compose
    secret file the admin service mounts (``store.secrets_dir``).
    """
    store = settings.store
    secret = Path(store.secrets_dir) / store.writer_user
    try:
        password = secret.read_text(encoding="ascii").strip()
    except OSError as exc:
        return f"cannot read the writer secret: {exc.strerror}"
    try:
        # pylint: disable=import-outside-toplevel
        import clickhouse_connect

        client = clickhouse_connect.get_client(
            **client_kwargs(store, store.writer_user, password)
        )
        try:
            columns = list(row)
            values = [[row[name] for name in columns]]
            client.insert("pipeline_health", values, column_names=columns)
        finally:
            client.close()
    except Exception as exc:  # pylint: disable=broad-exception-caught
        # Any driver or server error becomes a doctor warning, never a crash.
        return f"{exc.__class__.__name__}: {exc}"[:300]
    return None
