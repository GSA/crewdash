"""ASGI guard for the machine API: Host allowlist and security headers.

* A request whose ``Host`` header is not an allowed host with the API port (or
  an allowed ``host:port`` entry) gets 400 with an RFC 9457 problem body. This
  defeats DNS rebinding against the loopback-only API.
* Every response carries the strict Content-Security-Policy from
  contracts/api.openapi.yaml (``default-src 'none'; frame-ancestors 'none'``),
  ``nosniff``, ``no-referrer``, and frame denial, and never a CORS header, so no
  other web origin can read a response or pass a preflight.
* Event-stream responses also get ``X-Accel-Buffering: no`` and
  ``Cache-Control: no-cache`` so no proxy buffers server-sent events.

It is a plain ASGI middleware (not BaseHTTPMiddleware), so streaming responses
pass through unbuffered.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterable, MutableMapping
from typing import Any, Final

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

CONTENT_SECURITY_POLICY: Final[str] = "default-src 'none'; frame-ancestors 'none'"
SECURITY_HEADERS: Final[tuple[tuple[bytes, bytes], ...]] = (
    (b"content-security-policy", CONTENT_SECURITY_POLICY.encode("ascii")),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-frame-options", b"DENY"),
    (b"cross-origin-resource-policy", b"same-origin"),
)
STREAM_HEADERS: Final[tuple[tuple[bytes, bytes], ...]] = (
    (b"x-accel-buffering", b"no"),
    (b"cache-control", b"no-cache"),
)
NO_STORE: Final[tuple[bytes, bytes]] = (b"cache-control", b"no-store")
STRIPPED: Final[frozenset[bytes]] = frozenset(
    {
        b"access-control-allow-origin",
        b"access-control-allow-credentials",
        b"access-control-allow-methods",
        b"access-control-allow-headers",
        b"access-control-expose-headers",
        b"access-control-max-age",
        b"server",
    }
)


def host_forms(allowed_hosts: Iterable[str], port: int) -> frozenset[str]:
    """Return the accepted ``Host`` header values (lower case, with a port)."""
    forms: set[str] = set()
    for raw in allowed_hosts:
        host = raw.strip().lower()
        if not host:
            continue
        if host.startswith("["):
            has_port = "]:" in host
        else:
            has_port = host.count(":") == 1
        forms.add(host if has_port else f"{host}:{port}")
    return frozenset(forms)


def problem_body(status: int, title: str, detail: str) -> bytes:
    """Return an RFC 9457 problem document as bytes."""
    return json.dumps(
        {"type": "about:blank", "title": title, "status": status, "detail": detail}
    ).encode("utf-8")


def _with_security(headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    """Return headers without CORS or server headers, plus the security headers."""
    kept = [(name, value) for name, value in headers if name.lower() not in STRIPPED]
    names = {name.lower() for name, _ in kept}
    content_type = next(
        (value for name, value in kept if name.lower() == b"content-type"), b""
    )
    extra = list(SECURITY_HEADERS)
    if content_type.startswith(b"text/event-stream"):
        kept = [(n, v) for n, v in kept if n.lower() != b"cache-control"]
        extra.extend(STREAM_HEADERS)
    elif b"cache-control" not in names:
        extra.append(NO_STORE)
    present = {name.lower() for name, _ in kept}
    return kept + [(name, value) for name, value in extra if name not in present]


class GuardMiddleware:  # pylint: disable=too-few-public-methods
    """Rejects disallowed Host headers and adds security headers to every response."""

    def __init__(self, app: ASGIApp, allowed_hosts: Iterable[str], port: int) -> None:
        """Wrap ``app``; ``allowed_hosts`` and ``port`` come from Settings."""
        self.app = app
        self.allowed = host_forms(allowed_hosts, port)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle one ASGI connection."""
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        host = b""
        for name, value in scope.get("headers", []):
            if name.lower() == b"host":
                host = value
                break
        if host.decode("latin-1").strip().lower() not in self.allowed:
            body = problem_body(400, "Bad Request", "The Host header is not allowed.")
            headers = _with_security(
                [
                    (b"content-type", b"application/problem+json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ]
            )
            await send(
                {"type": "http.response.start", "status": 400, "headers": headers}
            )
            await send({"type": "http.response.body", "body": body})
            return

        async def guarded_send(message: Message) -> None:
            if message.get("type") == "http.response.start":
                message["headers"] = _with_security(list(message.get("headers", [])))
            await send(message)

        await self.app(scope, receive, guarded_send)
