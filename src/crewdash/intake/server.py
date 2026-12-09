"""The hook intake service: HTTP on the fixed port 8503, one spool line per hook.

Request path: the handler reads a bounded body, answers ``200`` with an
empty body at once (an empty 2xx is a success that can never block Claude
Code), and queues the body. One worker thread then parses, screens, hashes,
and appends the line to ``spool/hooks/<UTC date>.jsonl``, so the reply time
does not depend on the body and lines land in receive order. Problems never
reach Claude Code: they are written to ``spool/hooks/errors.jsonl`` (no body
content, ever) and logged to stderr.

Bounds: a body over ``ingest.max_record_bytes`` is drained and only its first
64 KiB kept (a ``truncated`` line); a declared or chunked body over
``HARD_CAP_BYTES`` gets ``413`` and the connection closes; a socket idle for
``SOCKET_TIMEOUT_SECONDS`` is dropped; at most ``QUEUE_SIZE`` posts wait for
the worker, and drops are counted in ``errors.jsonl``.
"""

from __future__ import annotations

import logging
import os
import queue
import socket
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Final

from crewdash.config import INTAKE_PORT, Settings
from crewdash.intake.screens import Screens
from crewdash.intake.seams import contracts_dir
from crewdash.intake.transform import (
    IntakeReject,
    build_line,
    build_truncated_line,
    dumps,
    error_line,
    parse_body,
    spool_file_name,
)

LOG = logging.getLogger("crewdash.intake")

HOOK_PATH: Final[str] = "/v1/hooks"
JSON_MEDIA_TYPE: Final[str] = "application/json"
"""The only body type accepted; a browser's simple POST cannot send it."""
HEAD_BYTES: Final[int] = 65536
"""Bytes of an oversized body kept for its meta fields."""
HARD_CAP_BYTES: Final[int] = 64 * 1024 * 1024
"""Bodies above this are refused unread (413) and the connection closed."""
SOCKET_TIMEOUT_SECONDS: Final[float] = 5.0
QUEUE_SIZE: Final[int] = 256
READ_CHUNK: Final[int] = 65536
ERRORS_FILE: Final[str] = "errors.jsonl"


@dataclass(frozen=True)
class IntakeLimits:
    """The service's capacity bounds: the body hard cap and the queue length."""

    hard_cap_bytes: int = HARD_CAP_BYTES
    queue_size: int = QUEUE_SIZE


@dataclass(frozen=True)
class Received:
    """One post as the handler hands it to the worker."""

    moment: datetime
    body: bytes
    body_bytes: int
    oversized: bool


@dataclass(frozen=True)
class Problem:
    """A request-level problem found by the handler, logged by the worker."""

    moment: datetime
    kind: str
    detail: str
    body_bytes: int = 0


class _BodyTooLarge(Exception):
    """The body exceeds the hard cap; answer 413 and close."""


class _BadRequest(Exception):
    """The framing is broken; answer 400 and close."""


def _append(path: Path, text: str) -> None:
    """Append one line with a single ``write`` on an ``O_APPEND`` descriptor."""
    data = (text + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        view = memoryview(data)
        while view:
            written = os.write(descriptor, view)
            view = view[written:]
    finally:
        os.close(descriptor)


class IntakeService:  # pylint: disable=too-many-instance-attributes
    """The HTTP listener, the queue, and the spool writer."""

    def __init__(
        self,
        settings: Settings,
        *,
        host: str | None = None,
        port: int = INTAKE_PORT,
        screens: Screens | None = None,
        limits: IntakeLimits = IntakeLimits(),
    ) -> None:
        """Serve on ``host`` (default ``Settings.bind_host``) and ``port``."""
        self.settings = settings
        self.host = settings.bind_host if host is None else host
        self.port = port
        self.spool_dir = settings.data_home / "spool" / "hooks"
        self.screens = screens or Screens.from_contracts(contracts_dir())
        self.max_record_bytes = settings.ingest.max_record_bytes
        self.hard_cap_bytes = limits.hard_cap_bytes
        self._queue: queue.Queue[Received | Problem | None] = queue.Queue(
            limits.queue_size
        )
        self._pending = 0
        self._pending_cv = threading.Condition()
        self._dropped = 0
        self._dropped_lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._threads: list[threading.Thread] = []

    # ------------------------------------------------------------------ life

    @property
    def address(self) -> tuple[str, int]:
        """Return the bound host and port (the port is real once started)."""
        if self._server is None:
            return (self.host, self.port)
        bound = self._server.socket.getsockname()
        return (str(bound[0]), int(bound[1]))

    def start(self) -> None:
        """Bind, then start the listener and the worker threads."""
        self.spool_dir.mkdir(parents=True, exist_ok=True)
        server_class = _Server6 if ":" in self.host else _Server
        server = server_class((self.host, self.port), _Handler)
        server.service = self
        self._server = server
        worker = threading.Thread(target=self._work, name="intake-writer", daemon=True)
        listener = threading.Thread(
            target=server.serve_forever, name="intake-http", daemon=True
        )
        self._threads = [worker, listener]
        worker.start()
        listener.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Stop listening, write what is queued, and stop the worker."""
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        self.flush(timeout)
        try:
            self._queue.put(None, timeout=timeout)
        except queue.Full:
            LOG.error("intake: the queue did not drain before shutdown")
        for thread in self._threads:
            thread.join(timeout)

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until every queued post is written; return False on timeout."""
        with self._pending_cv:
            return self._pending_cv.wait_for(lambda: self._pending == 0, timeout)

    # ----------------------------------------------------------------- queue

    def submit(self, item: Received | Problem) -> None:
        """Queue one item for the worker without blocking the handler."""
        with self._pending_cv:
            self._pending += 1
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            with self._pending_cv:
                self._pending -= 1
                self._pending_cv.notify_all()
            with self._dropped_lock:
                self._dropped += 1

    def _work(self) -> None:
        """Write queued items until the stop sentinel arrives."""
        while True:
            item = self._queue.get()
            if item is None:
                return
            try:
                self.process(item)
                self._report_drops()
            except Exception:  # pylint: disable=broad-exception-caught
                # The worker must outlive any single bad item; the traceback
                # goes to the container log.
                LOG.exception("intake: unexpected failure while writing a hook")
            finally:
                with self._pending_cv:
                    self._pending -= 1
                    self._pending_cv.notify_all()

    def _report_drops(self) -> None:
        """Record posts dropped because the queue was full."""
        with self._dropped_lock:
            dropped, self._dropped = self._dropped, 0
        if dropped:
            now = datetime.now(UTC)
            self._write_error(
                error_line(
                    now, "queue_full", f"{dropped} post(s) dropped", body_bytes=0
                )
            )

    # ----------------------------------------------------------------- write

    def process(self, item: Received | Problem) -> None:
        """Turn one item into a spool line or an error line and append it."""
        if isinstance(item, Problem):
            self._write_error(
                error_line(
                    item.moment, item.kind, item.detail, body_bytes=item.body_bytes
                )
            )
            return
        try:
            if item.oversized:
                line = build_truncated_line(
                    item.body, received=item.moment, body_bytes=item.body_bytes
                )
            else:
                line = build_line(
                    parse_body(item.body),
                    received=item.moment,
                    body_bytes=item.body_bytes,
                    content_hooks=self.settings.content.hooks,
                    screens=self.screens,
                )
        except IntakeReject as exc:
            self._write_error(
                error_line(
                    item.moment,
                    exc.kind,
                    exc.detail,
                    body_bytes=item.body_bytes,
                    event=exc.hook_event_name,
                )
            )
            return
        target = self.spool_dir / spool_file_name(item.moment)
        try:
            _append(target, dumps(line))
        except OSError as exc:
            LOG.error("intake: cannot append to %s: %s", target.name, exc)
            self._write_error(
                error_line(
                    item.moment,
                    "write_failed",
                    f"spool append failed: {exc.strerror or exc.__class__.__name__}",
                    body_bytes=item.body_bytes,
                    event=line["hook_event_name"],
                )
            )

    def _write_error(self, line: dict[str, object]) -> None:
        """Append one line to ``errors.jsonl``; log when even that fails."""
        try:
            _append(self.spool_dir / ERRORS_FILE, dumps(line))
        except OSError as exc:
            LOG.error("intake: cannot append to %s: %s (%s)", ERRORS_FILE, exc, line)


class _Server(ThreadingHTTPServer):
    """A threading HTTP server that knows its intake service."""

    daemon_threads = True
    allow_reuse_address = True
    service: IntakeService


class _Server6(_Server):
    """The same server on an IPv6 bind address."""

    address_family = socket.AF_INET6


class _Handler(BaseHTTPRequestHandler):
    """Answer at once with an empty body and hand the post to the worker."""

    protocol_version = "HTTP/1.1"
    server_version = "crewdash-intake"
    sys_version = ""
    timeout = SOCKET_TIMEOUT_SECONDS
    server: _Server

    def log_message(  # pylint: disable=redefined-builtin
        self, format: str, *args: object
    ) -> None:
        """Keep request logs out of stderr (problems go to errors.jsonl)."""
        del format, args

    def _reply(self, status: int, *, close: bool = False) -> None:
        """Send a status line and headers with an empty body."""
        self.send_response(status)
        self.send_header("Content-Length", "0")
        if status == 405:
            self.send_header("Allow", "POST")
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()

    def _read_exact(self, length: int, keep: int) -> bytes:
        """Read ``length`` bytes and return the first ``keep`` of them."""
        kept = bytearray()
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(READ_CHUNK, remaining))
            if not chunk:
                raise ConnectionError("the client closed the connection mid-body")
            remaining -= len(chunk)
            room = keep - len(kept)
            if room > 0:
                kept += chunk[:room]
        return bytes(kept)

    def _read_chunked(self, limit: int, cap: int) -> tuple[bytes, int]:
        """Read a chunked body; keep up to ``limit`` bytes; refuse over ``cap``."""
        kept = bytearray()
        total = 0
        while True:
            size_line = self.rfile.readline(1024)
            if not size_line:
                raise ConnectionError("the client closed the connection mid-body")
            try:
                size = int(size_line.split(b";", 1)[0].strip(), 16)
            except ValueError as exc:
                raise _BadRequest("bad chunk size") from exc
            if size < 0:
                raise _BadRequest("bad chunk size")
            if size == 0:
                break
            total += size
            if total > cap:
                raise _BodyTooLarge()
            kept += self._read_exact(size, max(0, limit - len(kept)))
            if self.rfile.readline(3) not in (b"\r\n", b"\n"):
                raise _BadRequest("bad chunk terminator")
        while self.rfile.readline(1024) not in (b"\r\n", b"\n", b""):
            continue
        return bytes(kept), total

    def _read_body(self, service: IntakeService) -> tuple[bytes, int, bool]:
        """Return (kept bytes, body size, oversized) for the request body."""
        limit = service.max_record_bytes
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            kept, total = self._read_chunked(limit + 1, service.hard_cap_bytes)
            oversized = total > limit
            return (kept[:HEAD_BYTES] if oversized else kept), total, oversized
        declared = self.headers.get("Content-Length")
        if declared is None:
            return b"", 0, False
        try:
            length = int(declared)
        except ValueError as exc:
            raise _BadRequest("bad Content-Length") from exc
        if length < 0:
            raise _BadRequest("bad Content-Length")
        if length > service.hard_cap_bytes:
            raise _BodyTooLarge()
        oversized = length > limit
        kept = self._read_exact(length, HEAD_BYTES if oversized else length)
        return kept, length, oversized

    def do_POST(self) -> None:  # pylint: disable=invalid-name
        """Accept a hook post."""
        service = self.server.service
        moment = datetime.now(UTC)
        # Every path submits before it replies: a client that sees the answer
        # and then asks the service to flush or stop finds the post queued.
        if self.path.split("?", 1)[0] != HOOK_PATH:
            service.submit(Problem(moment, "not_found", "POST to an unknown path"))
            self._reply(404, close=True)
            return
        refused = self._refused(moment)
        if refused is not None:
            self._reply(refused, close=True)
            return
        try:
            body, size, oversized = self._read_body(service)
        except _BodyTooLarge:
            service.submit(
                Problem(moment, "too_large", "the body exceeds the intake hard cap")
            )
            self._reply(413, close=True)
            return
        except _BadRequest as exc:
            service.submit(Problem(moment, "bad_request", str(exc)))
            self._reply(400, close=True)
            return
        except OSError:
            # ConnectionError and TimeoutError included: the client went away.
            self.close_connection = True
            service.submit(Problem(moment, "client_gone", "the body did not arrive"))
            return
        service.submit(Received(moment, body, size, oversized))
        self._reply(200)

    def _refused(self, moment: datetime) -> int | None:
        """Return the status to refuse a post that a browser could have sent.

        Claude Code's hooks post ``application/json`` and carry no ``Origin``.
        A web page can post to 127.0.0.1 without a preflight only with a
        form content type and always with an ``Origin`` header, so a post
        with either is refused before its body is read (and recorded).
        """
        service = self.server.service
        if self.headers.get("Origin") is not None:
            service.submit(
                Problem(moment, "forbidden_origin", "a browser-originated POST")
            )
            return 403
        media = self.headers.get("Content-Type", "").split(";", 1)[0].strip()
        if media.lower() != JSON_MEDIA_TYPE:
            service.submit(
                Problem(moment, "unsupported_type", "the body is not application/json")
            )
            return 415
        return None

    def _not_allowed(self) -> None:
        """Answer any other method on the hook path with 405, elsewhere 404."""
        if self.path.split("?", 1)[0] == HOOK_PATH:
            self._reply(405, close=True)
        else:
            self._reply(404, close=True)

    do_GET = _not_allowed  # noqa: N815
    do_PUT = _not_allowed  # noqa: N815
    do_DELETE = _not_allowed  # noqa: N815
    do_PATCH = _not_allowed  # noqa: N815
    do_HEAD = _not_allowed  # noqa: N815
