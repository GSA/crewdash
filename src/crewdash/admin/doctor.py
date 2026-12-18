"""``crewdash-svc admin doctor``: diagnose an installed stack from inside it.

Runs in the one-shot admin container (``crewdash doctor``), which mounts the
whole data home and sits on the Compose backend network, so it can read every
rendered file and reach every service by name. Each check is ``ok``, ``warn``
(works, but needs attention), or ``fail``. The host script adds what only the
host can see: whether ``curl`` is installed for the SessionStart hook
(``--host-curl``). Exit 0 when nothing fails, 11 otherwise.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import shutil
import socket
import tempfile
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from crewdash.admin import det06
from crewdash.admin.common import Check, data_home_from_env, report
from crewdash.admin.secrets import (
    AUDIT_KEY_FILE,
    SECRETS_DIR,
    database_users,
    valid_password,
)
from crewdash.config import (
    CONFIG_FILE_NAME,
    INTAKE_PORT,
    ConfigError,
    Settings,
    load_settings,
)
from crewdash.intake.seams import SubParsers

EXIT_PROBLEMS: Final[int] = 11
HOOK_URL: Final[str] = f"http://127.0.0.1:{INTAKE_PORT}/v1/hooks"
PROBE_TIMEOUT_SECONDS: Final[float] = 2.0
LOW_DISK_BYTES: Final[int] = 2 * 1024**3
CONTENT_SWITCHES: Final[tuple[str, ...]] = (
    "OTEL_LOG_USER_PROMPTS",
    "OTEL_LOG_ASSISTANT_RESPONSES",
    "OTEL_LOG_TOOL_DETAILS",
    "OTEL_LOG_TOOL_CONTENT",
)
REQUIRED_PATHS: Final[tuple[str, ...]] = (
    "crewdash.yaml",
    "claude.env",
    "compose/compose.yaml",
    "compose/compose.workspaces.yaml",
    "compose/.env",
    "plugin/crewdash-hooks/.claude-plugin/plugin.json",
    "plugin/crewdash-hooks/hooks/hooks.json",
    "spool/hooks",
    "spool/otlp",
    "spool/uploads",
    "tokens",
    "watermarks",
    "audit",
    "keys",
    "backups",
)


def _tcp(host: str, port: int) -> str | None:
    """Return None when a TCP connection opens, else the reason."""
    try:
        with socket.create_connection((host, port), timeout=PROBE_TIMEOUT_SECONDS):
            return None
    except OSError as exc:
        return exc.strerror or exc.__class__.__name__


def _http(
    host: str, port: int, path: str, host_header: str | None = None
) -> str | None:
    """Return None when GET ``path`` answers 200, else the reason.

    ``host_header`` replaces the Host header http.client would derive from
    ``host`` (the API accepts only the hosts in ``allowed_hosts``).
    """
    connection = http.client.HTTPConnection(host, port, timeout=PROBE_TIMEOUT_SECONDS)
    headers = {"Host": host_header} if host_header else {}
    try:
        connection.request("GET", path, headers=headers)
        status = connection.getresponse().status
        return None if status == 200 else f"HTTP {status}"
    except (OSError, http.client.HTTPException) as exc:
        return str(exc) or exc.__class__.__name__
    finally:
        connection.close()


def check_layout(home: Path) -> Check:
    """Every file and folder the stack and the launcher rely on exists."""
    missing = [item for item in REQUIRED_PATHS if not (home / item).exists()]
    if missing:
        return Check(
            "layout",
            "fail",
            f"missing {', '.join(missing)}; re-run install to render them",
        )
    return Check("layout", "ok", "rendered files and folders present")


def check_secrets(home: Path) -> Check:
    """Every ClickHouse password file is present and well formed."""
    bad = []
    for user in database_users():
        path = home / SECRETS_DIR / user
        if not path.is_file() or not valid_password(
            path.read_text(encoding="ascii", errors="replace")
        ):
            bad.append(user)
    if bad:
        return Check(
            "secrets",
            "fail",
            f"missing or malformed password for {', '.join(bad)}; re-run install",
        )
    return Check("secrets", "ok", "database passwords present")


def check_audit_key(home: Path) -> Check:
    """The audit signing key exists."""
    if (home / AUDIT_KEY_FILE).is_file():
        return Check("audit_key", "ok", f"{AUDIT_KEY_FILE} present")
    return Check("audit_key", "fail", f"{AUDIT_KEY_FILE} missing; re-run install")


def _hook_entries(document: Any) -> list[tuple[str, dict[str, Any]]]:
    """Return (event, hook) pairs from a hooks.json document."""
    pairs: list[tuple[str, dict[str, Any]]] = []
    hooks = document.get("hooks") if isinstance(document, dict) else None
    if not isinstance(hooks, dict):
        return pairs
    for event, groups in hooks.items():
        for group in groups if isinstance(groups, list) else []:
            inner = group.get("hooks") if isinstance(group, dict) else None
            for hook in inner if isinstance(inner, list) else []:
                if isinstance(hook, dict):
                    pairs.append((str(event), hook))
    return pairs


def check_plugin(home: Path) -> Check:
    """The data home's plugin copy posts every hook to the fixed intake URL."""
    path = home / "plugin/crewdash-hooks/hooks/hooks.json"
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return Check("plugin", "fail", f"cannot read hooks.json: {exc}")
    entries = _hook_entries(document)
    wrong = [
        event
        for event, hook in entries
        if hook.get("type") == "http" and hook.get("url") != HOOK_URL
    ]
    session_start = [hook for event, hook in entries if event == "SessionStart"]
    if wrong or not entries:
        return Check("plugin", "fail", f"hook URL is not {HOOK_URL}: {wrong}")
    if not any(
        hook.get("type") == "command" and hook.get("async") is True
        for hook in session_start
    ):
        return Check("plugin", "warn", "SessionStart has no async command hook")
    return Check("plugin", "ok", f"{len(entries)} hooks post to {HOOK_URL}")


def check_claude_env(home: Path) -> Check:
    """``claude.env`` turns telemetry on and keeps every content switch off."""
    try:
        lines = (home / "claude.env").read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return Check("claude_env", "fail", f"cannot read claude.env: {exc.strerror}")
    values: dict[str, str] = {}
    for line in lines:
        name, sep, value = line.partition("=")
        if sep and not line.startswith("#"):
            values[name] = value
    problems = []
    if values.get("CLAUDE_CODE_ENABLE_TELEMETRY") != "1":
        problems.append("telemetry is not enabled")
    problems += [
        f"{name} is not 0" for name in CONTENT_SWITCHES if values.get(name) != "0"
    ]
    if problems:
        return Check("claude_env", "fail", "; ".join(problems) + "; re-run install")
    return Check("claude_env", "ok", "telemetry on, content logging off")


def check_content(settings: Settings) -> Check:
    """Report any content switch an operator turned on."""
    switches = settings.content
    on = [name for name in ("hooks", "transcripts", "otel") if getattr(switches, name)]
    if on:
        return Check(
            "content_switches",
            "warn",
            f"content storage is on for {', '.join(on)} (crewdash.yaml content.*)",
        )
    return Check("content_switches", "ok", "no content is stored")


def check_spool(home: Path) -> Check:
    """The hook spool folder is writable by the services' UID."""
    folder = home / "spool" / "hooks"
    try:
        descriptor, name = tempfile.mkstemp(prefix=".doctor.", dir=folder)
        os.close(descriptor)
        Path(name).unlink()
    except OSError as exc:
        return Check("spool_writable", "fail", f"spool/hooks: {exc.strerror}")
    return Check("spool_writable", "ok", "spool/hooks writable")


def check_intake_errors(home: Path, now: datetime) -> Check:
    """Summarize the intake's own errors from the last 24 hours."""
    path = home / "spool" / "hooks" / "errors.jsonl"
    if not path.is_file():
        return Check("intake_errors", "ok", "no intake errors recorded")
    since = now - timedelta(hours=24)
    kinds: Counter[str] = Counter()
    with path.open(encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            try:
                item = json.loads(raw)
                moment = datetime.strptime(item["ts"], "%Y-%m-%dT%H:%M:%S.%fZ")
            except (ValueError, KeyError, TypeError):
                kinds["unreadable_line"] += 1
                continue
            if moment.replace(tzinfo=UTC) >= since:
                kinds[str(item.get("error", "unknown"))] += 1
    if kinds:
        summary = ", ".join(f"{kind} x{count}" for kind, count in sorted(kinds.items()))
        return Check("intake_errors", "warn", f"last 24 h: {summary}")
    return Check("intake_errors", "ok", "no intake errors in the last 24 h")


def check_disk(home: Path) -> Check:
    """Warn when the data home's disk runs low."""
    try:
        free = shutil.disk_usage(home).free
    except OSError as exc:
        return Check("disk", "fail", f"cannot read free space: {exc.strerror}")
    detail = f"{free / 1024**3:.1f} GiB free for the data home"
    return Check("disk", "warn" if free < LOW_DISK_BYTES else "ok", detail)


def check_services(settings: Settings) -> list[Check]:
    """Reach every service over the backend network."""
    store = settings.store
    api_port = settings.ports.api
    # The API's Host allowlist (allowed_hosts) rejects "api:<port>" by design,
    # so the probe presents itself as a loopback client.
    api_host = f"127.0.0.1:{api_port}"
    probes: list[tuple[str, Callable[[], str | None]]] = [
        ("intake", lambda: _tcp("intake", INTAKE_PORT)),
        ("api", lambda: _http("api", api_port, "/v1/health", host_header=api_host)),
        ("ui", lambda: _tcp("ui", settings.ports.ui)),
        ("clickhouse", lambda: _http(store.host, store.http_port, "/ping")),
        # The collector's health_check extension (docker/compose.yaml).
        ("collector", lambda: _http("collector", 13133, "/")),
    ]
    checks = []
    for name, probe in probes:
        problem = probe()
        if problem is None:
            checks.append(Check(f"service_{name}", "ok", "reachable"))
            continue
        checks.append(
            Check(
                f"service_{name}",
                "fail",
                f"unreachable ({problem}); see crewdash status, crewdash logs {name}",
            )
        )
    return checks


def check_host_curl(answer: str) -> Check:
    """Report the host's curl, which the async SessionStart hook runs."""
    if answer == "yes":
        return Check("host_curl", "ok", "curl found on the host")
    if answer == "no":
        return Check(
            "host_curl",
            "warn",
            "curl is not on the host PATH: SessionStart hooks will not reach the "
            "intake (install curl; other hooks are unaffected)",
        )
    return Check("host_curl", "ok", "not checked")


def published_ports(settings: Settings, spec: str | None) -> tuple[int, ...]:
    """Return the host ports the project publishes (``--published-ports``).

    Without the option, the settings' ports stand in (the intake at 8503).
    """
    if spec:
        return tuple(int(item) for item in spec.split(",") if item.strip().isdigit())
    ports = settings.ports
    return (ports.ui, ports.api, ports.otlp_grpc, ports.otlp_http, ports.intake)


def check_det06(
    settings: Settings,
    evidence: Path | None,
    ports: Sequence[int],
    *,
    record_reading: bool,
) -> list[Check]:
    """DET-06: no non-loopback listener and no egress from the pipeline itself.

    The host script collects the evidence (see :mod:`crewdash.admin.det06`);
    with ``record_reading`` the result is also stored as one pipeline_health
    reading (component ``self_check``, check ``det06``) as the writer user.
    """
    name = "det06_self_check"
    if evidence is None:
        detail = "not collected (crewdash doctor collects it on the host)"
        return [Check(name, "warn", detail)]
    result = det06.self_check(evidence, ports)
    if result.findings:
        shown = ", ".join(result.findings[:10])
        detail = f"{len(result.findings)} finding(s): {shown}"
    elif result.missing:
        detail = f"no finding; not read: {', '.join(result.missing)}"
    else:
        detail = (
            "no listener off 127.0.0.1 on the published ports; no egress from "
            + ", ".join(det06.EDGE_SERVICES)
        )
    checks = [Check(name, result.status, detail)]
    if record_reading:
        problem = det06.record(det06.reading(result), settings)
        if problem is None:
            recorded = Check("det06_recorded", "ok", "pipeline_health reading written")
        else:
            detail = f"pipeline_health not written: {problem}"
            recorded = Check("det06_recorded", "warn", detail)
        checks.append(recorded)
    return checks


def diagnose(  # pylint: disable=too-many-arguments
    home: Path,
    *,
    host_curl: str = "unknown",
    services: bool = True,
    det06_dir: Path | None = None,
    ports_spec: str | None = None,
) -> list[Check]:
    """Return every doctor check for the data home at ``home``."""
    checks: list[Check] = []
    config = home / CONFIG_FILE_NAME
    try:
        settings = load_settings(config if config.is_file() else None)
        checks.append(Check("settings", "ok", "crewdash.yaml and environment valid"))
    except ConfigError as exc:
        checks.append(Check("settings", "fail", f"{exc}; fix crewdash.yaml"))
        settings = Settings()
    checks += [
        check_layout(home),
        check_secrets(home),
        check_audit_key(home),
        check_plugin(home),
        check_claude_env(home),
        check_content(settings),
        check_spool(home),
        check_intake_errors(home, datetime.now(UTC)),
        check_disk(home),
    ]
    if services:
        checks += check_services(settings)
    checks.append(check_host_curl(host_curl))
    checks += check_det06(
        settings,
        det06_dir,
        published_ports(settings, ports_spec),
        record_reading=services and det06_dir is not None,
    )
    return checks


def run(args: argparse.Namespace) -> int:
    """Run ``admin doctor``; return 0 or 11."""
    home = Path(args.data_home)
    evidence = getattr(args, "det06_dir", None)
    checks = diagnose(
        home,
        host_curl=args.host_curl,
        services=not args.skip_services,
        det06_dir=Path(evidence) if evidence else None,
        ports_spec=getattr(args, "published_ports", None),
    )
    ok = report("doctor", checks, as_json=args.json)
    return 0 if ok else EXIT_PROBLEMS


def register(tasks: SubParsers[argparse.ArgumentParser]) -> None:
    """Add the ``doctor`` task."""
    parser = tasks.add_parser("doctor", help="diagnose the installed stack")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument(
        "--host-curl",
        choices=("yes", "no", "unknown"),
        default="unknown",
        help="whether the host has curl (the setup script checks)",
    )
    parser.add_argument(
        "--skip-services", action="store_true", help="do not probe the services"
    )
    parser.add_argument(
        "--det06-dir",
        metavar="DIR",
        help="DET-06 evidence the setup script collected (listeners, TCP tables)",
    )
    parser.add_argument(
        "--published-ports",
        metavar="LIST",
        help="comma-separated host ports the project publishes",
    )
    parser.add_argument("--data-home", default=str(data_home_from_env()), metavar="DIR")
    parser.set_defaults(func=run)
