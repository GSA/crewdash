"""``crewdash-svc admin render``: lay out the data home from the setup options.

Runs in the one-shot admin container with only the data home mounted at
``/data`` (``$CREWDASH_HOME``), as the services' UID and GID. It:

* creates the data-home folders (``compose/``, ``spool/hooks``, ``keys/``, ...);
* writes ``crewdash.yaml`` from the options, keeping every key the options do
  not set (an operator's edits survive a re-install);
* copies the Compose files, the collector and ClickHouse configs, and the hook
  plugin out of the image (``--source``, the image's ``/opt/crewdash``), so the
  checkout is not needed after install;
* renders ``compose/.env`` (with ``docker/compose.defaults.env`` merged in),
  ``compose/compose.workspaces.yaml`` (read-only workspace and transcripts
  mounts), and ``claude.env`` (the telemetry variables ``crewdash claude``
  exports, from ``contracts/otel_mapping.yaml`` ``launcher_env``).

Host paths arrive as strings from the setup script and are written as given;
nothing here can check them, because only the data home is mounted. Every file
is written only when its bytes change.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import yaml

from crewdash.admin.common import (
    AdminError,
    data_home_from_env,
    ensure_dir,
    write_if_changed,
)
from crewdash.config import CONFIG_FILE_NAME, INTAKE_PORT, ConfigError, load_settings
from crewdash.intake.seams import SubParsers, source_root

DEFAULT_IMAGE: Final[str] = "crewdash:local"

DATA_DIRS: Final[tuple[tuple[str, int], ...]] = (
    ("compose", 0o755),
    ("compose/secrets", 0o700),
    ("compose/config", 0o755),
    ("compose/config/clickhouse", 0o755),
    ("compose/config/clickhouse/config.d", 0o755),
    ("compose/config/clickhouse/users.d", 0o755),
    ("bin", 0o755),
    ("plugin", 0o755),
    ("spool", 0o755),
    ("spool/hooks", 0o700),
    ("spool/otlp", 0o700),
    ("spool/uploads", 0o700),
    ("tokens", 0o700),
    ("watermarks", 0o700),
    ("audit", 0o700),
    ("keys", 0o700),
    ("backups", 0o700),
    ("logs", 0o700),
)
"""Data-home folders the Compose binds expect to exist (create_host_path false)."""

COPIES: Final[tuple[tuple[str, str], ...]] = (
    ("docker/compose.yaml", "compose/compose.yaml"),
    ("docker/compose.selinux.yaml", "compose/compose.selinux.yaml"),
    ("config/otelcol.yaml", "compose/config/otelcol.yaml"),
    (
        "config/clickhouse/config.d/crewdash.yaml",
        "compose/config/clickhouse/config.d/crewdash.yaml",
    ),
    (
        "config/clickhouse/users.d/crewdash.yaml",
        "compose/config/clickhouse/users.d/crewdash.yaml",
    ),
)
"""(source in the image, target in the data home), per docker/compose.yaml."""

DEFAULTS_ENV: Final[str] = "docker/compose.defaults.env"
OTEL_MAPPING: Final[str] = "contracts/otel_mapping.yaml"
PLUGIN_SOURCE: Final[str] = "plugins/crewdash-hooks"
PLUGIN_TARGET: Final[str] = "plugin/crewdash-hooks"
ENV_FILE: Final[str] = "compose/.env"
WORKSPACES_FILE: Final[str] = "compose/compose.workspaces.yaml"
CLAUDE_ENV_FILE: Final[str] = "claude.env"

PORT_KEYS: Final[tuple[str, ...]] = ("ui", "api", "otlp_grpc", "otlp_http")

CLAUDE_EXPORTER_ENV: Final[tuple[tuple[str, str], ...]] = (
    ("OTEL_METRICS_EXPORTER", "otlp"),
    ("OTEL_LOGS_EXPORTER", "otlp"),
    ("OTEL_TRACES_EXPORTER", "otlp"),
    ("CLAUDE_CODE_ENHANCED_TELEMETRY_BETA", "1"),
    ("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc"),
    # Standard OpenTelemetry SDK names; the metric interval is set by the
    # launcher (Architecture: metrics every 10 s), logs keep the 5 s default.
    # unverified: these two names are not documented.
    ("OTEL_METRIC_EXPORT_INTERVAL", "10000"),
    ("OTEL_LOGS_EXPORT_INTERVAL", "5000"),
)
"""Exporter settings ``crewdash claude`` adds to ``launcher_env``."""

DEFAULT_PROJECT: Final[str] = "crewdash"
"""The Compose project of the live stack."""

_PROJECT_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_IMAGE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}$")
_RENDERED_HEADER: Final[str] = (
    "# Rendered by crewdash-svc admin render; edits here are overwritten.\n"
)


@dataclass(frozen=True)
class RenderOptions:  # pylint: disable=too-many-instance-attributes
    """The options the setup script passes to ``admin render``.

    ``project`` is the Compose project name (a drill next to the live stack
    uses its own); ``intake_port`` is the host port the intake publishes, which
    only a non-default project may move (None keeps the rendered value).
    """

    host_data_home: str
    uid: int
    gid: int
    image: str = DEFAULT_IMAGE
    workspaces: tuple[str, ...] | None = None
    transcripts: str | None = None
    no_transcripts: bool = False
    ports: Mapping[str, int] = field(default_factory=dict)
    project: str = DEFAULT_PROJECT
    intake_port: int | None = None


def check_project(name: str) -> str:
    """Return a valid Compose project name or fail."""
    if not _PROJECT_NAME.match(name):
        raise AdminError(
            f"--project: {name!r} is not a Compose project name "
            "(lowercase letters, digits, - and _, starting with a letter or digit)"
        )
    return name


def parse_ports(spec: str, project: str = DEFAULT_PROJECT) -> dict[str, int]:
    """Parse ``ui=<n>,api=<n>,otlp_grpc=<n>,otlp_http=<n>[,intake=<n>]``.

    The intake port is fixed at 8503 for the default project, because the hook
    plugin's URL takes no variables; another project (a drill) may move it, and
    it is then returned under ``intake``.
    """
    ports: dict[str, int] = {}
    for item in (part.strip() for part in spec.split(",")):
        if not item:
            continue
        key, sep, value = item.partition("=")
        key = key.strip()
        if not sep or not value.strip().isdigit():
            raise AdminError(f"--ports: expected name=<port>, got {item!r}")
        port = int(value)
        if key not in (*PORT_KEYS, "intake"):
            raise AdminError(
                f"--ports: unknown name {key!r}; use {', '.join(PORT_KEYS)}"
            )
        if not 1 <= port <= 65535:
            raise AdminError(f"--ports: {key} must be within 1-65535, got {port}")
        if key == "intake" and port == INTAKE_PORT:
            continue
        if key == "intake" and project == DEFAULT_PROJECT:
            raise AdminError(
                f"--ports: the intake port is fixed at {INTAKE_PORT} for the "
                f"{DEFAULT_PROJECT} project (the hook URL takes no variables)"
            )
        ports[key] = port
    return ports


def _check_host_path(kind: str, value: str) -> str:
    """Reject host paths the Compose files cannot use as given."""
    if not value or "\n" in value or "\r" in value:
        raise AdminError(f"{kind}: empty or multi-line path")
    if value.startswith("~"):
        raise AdminError(f"{kind}: pass an absolute path, not {value!r}")
    return value


def merge_settings(
    existing: Mapping[str, Any], options: RenderOptions
) -> dict[str, Any]:
    """Return ``crewdash.yaml`` as a mapping: the options over the existing keys."""
    merged: dict[str, Any] = dict(existing)
    merged["data_home"] = _check_host_path("--host-data-home", options.host_data_home)
    if options.workspaces is not None:
        merged["workspace_roots"] = [
            _check_host_path("--workspace", item) for item in options.workspaces
        ]
    elif not isinstance(merged.get("workspace_roots"), list):
        merged["workspace_roots"] = []
    if options.no_transcripts:
        merged["transcripts_dir"] = None
    elif options.transcripts is not None:
        merged["transcripts_dir"] = _check_host_path(
            "--transcripts", options.transcripts
        )
    elif "transcripts_dir" not in merged:
        merged["transcripts_dir"] = None
    ports = merged.get("ports")
    merged_ports: dict[str, Any] = dict(ports) if isinstance(ports, dict) else {}
    merged_ports.update(options.ports)
    if merged_ports:
        merged["ports"] = merged_ports
    return merged


def _settings_yaml(merged: Mapping[str, Any]) -> bytes:
    """Serialize ``crewdash.yaml`` with a short header."""
    header = (
        "# crew-dash settings for this data home, written by crewdash-svc admin\n"
        "# render from the setup options. Keys the options do not set are kept.\n"
        "# See config/crewdash.example.yaml for every key.\n"
    )
    body = yaml.safe_dump(dict(merged), sort_keys=False, default_flow_style=False)
    return (header + body).encode("utf-8")


def _write_settings(home: Path, options: RenderOptions) -> bool:
    """Write ``crewdash.yaml`` when its meaning changes; return True if written.

    The comparison is semantic, so an operator's comments survive a re-install
    with the same options.
    """
    path = home / CONFIG_FILE_NAME
    existing: dict[str, Any] = {}
    if path.is_file():
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        if loaded is not None and not isinstance(loaded, dict):
            raise AdminError(f"{CONFIG_FILE_NAME} must hold a mapping")
        existing = loaded or {}
    merged = merge_settings(existing, options)
    descriptor, temp_name = tempfile.mkstemp(
        prefix=".crewdash.", suffix=".yaml", dir=home
    )
    temp = Path(temp_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(_settings_yaml(merged))
        try:
            load_settings(temp, environ={})
        except ConfigError as exc:
            raise AdminError(
                f"the resulting {CONFIG_FILE_NAME} is invalid: {exc}"
            ) from exc
        if merged == existing:
            return False
        os.chmod(temp, 0o644)
        os.replace(temp, path)
        return True
    finally:
        temp.unlink(missing_ok=True)


def _require(source: Path, relative: str) -> Path:
    """Return a file of the image tree, or fail naming it."""
    path = source / relative
    if not path.is_file():
        raise AdminError(f"{relative} is missing from {source} (rebuild the app image)")
    return path


def render_env(
    options: RenderOptions,
    merged_ports: Mapping[str, int],
    hot_days: int,
    defaults: str,
) -> bytes:
    """Return ``compose/.env``: rendered values, then the image's defaults.

    ``merged_ports`` holds the four configurable ports and ``intake``.
    """
    if not _IMAGE_REF.match(options.image):
        raise AdminError(f"--image: not an image reference: {options.image!r}")
    if options.project == DEFAULT_PROJECT and merged_ports["intake"] != INTAKE_PORT:
        raise AdminError(f"the {DEFAULT_PROJECT} project keeps intake on {INTAKE_PORT}")
    values: list[tuple[str, str]] = [
        ("CREWDASH_PROJECT", check_project(options.project)),
        ("CREWDASH_UID", str(options.uid)),
        ("CREWDASH_GID", str(options.gid)),
        ("CREWDASH_IMAGE", options.image),
        ("CREWDASH_PORT_UI", str(merged_ports["ui"])),
        ("CREWDASH_PORT_API", str(merged_ports["api"])),
        ("CREWDASH_PORT_OTLP_GRPC", str(merged_ports["otlp_grpc"])),
        ("CREWDASH_PORT_OTLP_HTTP", str(merged_ports["otlp_http"])),
        ("CREWDASH_PORT_INTAKE", str(merged_ports["intake"])),
        ("CREWDASH_OTEL_TTL", f"{hot_days * 24}h"),
    ]
    rendered = {name for name, _ in values}
    lines = [_RENDERED_HEADER.rstrip("\n")]
    lines += [f"{name}={value}" for name, value in values]
    lines.append(f"# From {DEFAULTS_ENV} in the image:")
    for raw in defaults.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, _value = line.partition("=")
        if not sep or not _ENV_NAME.match(name):
            raise AdminError(f"{DEFAULTS_ENV}: not a NAME=value line: {line!r}")
        if name not in rendered:
            lines.append(line)
    return ("\n".join(lines) + "\n").encode("utf-8")


def _bind(source: str, target: str) -> dict[str, Any]:
    """Return one long-syntax read-only bind that never creates its source."""
    return {
        "type": "bind",
        "source": source,
        "target": target,
        "read_only": True,
        "bind": {"create_host_path": False},
    }


def render_workspaces(workspaces: Sequence[str], transcripts: str | None) -> bytes:
    """Return ``compose.workspaces.yaml``: read-only mounts for ingest alone.

    Workspace roots and the transcripts directory reach the ingest container
    only (Data handling). ``crewdash backfill`` runs as a one-shot of the
    ingest service for that reason, so the admin service mounts neither.
    """
    targets = [f"/workspace/{index}" for index in range(len(workspaces))]
    ingest: dict[str, Any] = {
        "environment": {
            "CREWDASH_WORKSPACE": ":".join(targets),
            "CREWDASH_TRANSCRIPTS": "/transcripts" if transcripts else "",
        }
    }
    binds = [_bind(src, dst) for src, dst in zip(workspaces, targets, strict=True)]
    if transcripts:
        binds.append(_bind(transcripts, "/transcripts"))
    if binds:
        ingest["volumes"] = binds
    document = {"services": {"ingest": ingest}}
    body = yaml.safe_dump(document, sort_keys=False, default_flow_style=False)
    header = _RENDERED_HEADER + (
        "# Read-only workspace roots and the transcripts directory, for the ingest\n"
        "# service alone (crewdash backfill runs as a one-shot of it).\n"
    )
    return (header + body).encode("utf-8")


def render_claude_env(mapping_text: str, otlp_grpc_port: int) -> bytes:
    """Return ``claude.env`` from ``launcher_env`` plus the exporter settings."""
    data = yaml.safe_load(mapping_text)
    launcher = data.get("launcher_env") if isinstance(data, dict) else None
    if not isinstance(launcher, dict):
        raise AdminError(f"{OTEL_MAPPING} has no launcher_env")
    to_set = launcher.get("set") or {}
    to_unset = launcher.get("unset") or []
    if not isinstance(to_set, dict) or not isinstance(to_unset, list):
        raise AdminError(f"{OTEL_MAPPING}: launcher_env set/unset are malformed")
    pairs = [(str(name), str(value)) for name, value in to_set.items()]
    pairs += list(CLAUDE_EXPORTER_ENV)
    pairs.append(("OTEL_EXPORTER_OTLP_ENDPOINT", f"http://127.0.0.1:{otlp_grpc_port}"))
    lines = [
        "# Rendered by crewdash-svc admin render: the variables crewdash claude",
        "# exports before it starts claude. Content logging stays off.",
    ]
    for name, value in pairs:
        if not _ENV_NAME.match(name) or "\n" in value:
            raise AdminError(f"claude.env: refusing {name!r}")
        lines.append(f"{name}={value}")
    for name in to_unset:
        if not isinstance(name, str) or not _ENV_NAME.match(name):
            raise AdminError(f"claude.env: refusing unset {name!r}")
        lines.append(f"unset {name}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _copy_plugin(source: Path, target: Path) -> list[str]:
    """Mirror the plugin tree into the data home; return the changed paths."""
    if not (source / ".claude-plugin" / "plugin.json").is_file():
        raise AdminError(f"{PLUGIN_SOURCE} is missing from the image (rebuild it)")
    changed: list[str] = []
    wanted: set[Path] = set()
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        if path.is_dir():
            ensure_dir(target / relative, 0o755)
            continue
        wanted.add(relative)
        if write_if_changed(target / relative, path.read_bytes(), 0o644):
            changed.append(f"{PLUGIN_TARGET}/{relative.as_posix()}")
    for path in sorted(target.rglob("*"), reverse=True):
        relative = path.relative_to(target)
        if path.is_file() and relative not in wanted:
            # A file the image no longer ships: the mirror must match the image.
            path.unlink()
            changed.append(f"{PLUGIN_TARGET}/{relative.as_posix()} (removed)")
    return changed


@dataclass
class RenderResult:
    """What ``render`` changed, as data-home-relative paths."""

    changed: list[str] = field(default_factory=list)


def _rendered_intake_port(home: Path, project: str) -> int:
    """Return the intake host port the current ``.env`` publishes (or 8503).

    The default project always gets 8503; a drill keeps the port it was
    installed with when a later render does not pass one.
    """
    if project == DEFAULT_PROJECT:
        return INTAKE_PORT
    try:
        lines = (home / ENV_FILE).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return INTAKE_PORT
    for line in reversed(lines):
        name, _sep, value = line.partition("=")
        if name == "CREWDASH_PORT_INTAKE" and value.isdigit():
            return int(value)
    return INTAKE_PORT


def _rendered_files(
    home: Path, source: Path, options: RenderOptions
) -> dict[str, tuple[bytes, int]]:
    """Return {data-home path: (bytes, mode)} for every rendered file."""
    settings = load_settings(home / CONFIG_FILE_NAME, environ={})
    ports = {name: int(getattr(settings.ports, name)) for name in PORT_KEYS}
    # The intake port never enters crewdash.yaml (the services' settings fix it
    # at 8503 inside the container); only the published host port can move.
    ports["intake"] = (
        options.intake_port
        if options.intake_port is not None
        else _rendered_intake_port(home, options.project)
    )
    defaults = _require(source, DEFAULTS_ENV).read_text(encoding="utf-8")
    raw = yaml.safe_load((home / CONFIG_FILE_NAME).read_text(encoding="utf-8")) or {}
    transcripts = raw.get("transcripts_dir")
    mapping = _require(source, OTEL_MAPPING).read_text(encoding="utf-8")
    return {
        ENV_FILE: (
            render_env(options, ports, settings.retention.hot_days, defaults),
            0o600,
        ),
        WORKSPACES_FILE: (
            render_workspaces(
                [str(item) for item in raw.get("workspace_roots") or []],
                str(transcripts) if transcripts is not None else None,
            ),
            0o644,
        ),
        CLAUDE_ENV_FILE: (render_claude_env(mapping, ports["otlp_grpc"]), 0o644),
    }


def render(home: Path, source: Path, options: RenderOptions) -> RenderResult:
    """Lay out ``home`` from ``options`` and the image tree at ``source``."""
    result = RenderResult()
    if not home.is_dir():
        raise AdminError(f"the data home {home} is not mounted")
    for relative, mode in DATA_DIRS:
        if ensure_dir(home / relative, mode):
            result.changed.append(f"{relative}/")
    if _write_settings(home, options):
        result.changed.append(CONFIG_FILE_NAME)
    for src, dst in COPIES:
        if write_if_changed(home / dst, _require(source, src).read_bytes(), 0o644):
            result.changed.append(dst)
    for relative, (data, mode) in _rendered_files(home, source, options).items():
        if write_if_changed(home / relative, data, mode):
            result.changed.append(relative)
    result.changed += _copy_plugin(source / PLUGIN_SOURCE, home / PLUGIN_TARGET)
    return result


def options_from_args(args: argparse.Namespace) -> RenderOptions:
    """Build :class:`RenderOptions` from the parsed command line."""
    project = check_project(args.project)
    ports = parse_ports(args.ports, project) if args.ports else {}
    intake = ports.pop("intake", None)
    return RenderOptions(
        host_data_home=args.host_data_home,
        uid=args.uid,
        gid=args.gid,
        image=args.image,
        workspaces=tuple(args.workspace) if args.workspace is not None else None,
        transcripts=args.transcripts,
        no_transcripts=args.no_transcripts,
        ports=ports,
        project=project,
        intake_port=intake,
    )


def run(args: argparse.Namespace) -> int:
    """Run ``admin render``; return the exit status."""
    try:
        result = render(
            Path(args.data_home), Path(args.source), options_from_args(args)
        )
    except (AdminError, ConfigError, OSError, yaml.YAMLError) as exc:
        print(f"render: {exc}", file=sys.stderr)
        return 1
    if result.changed:
        print(f"render: {len(result.changed)} change(s)")
        for item in result.changed:
            print(f"  {item}")
    else:
        print("render: no changes")
    return 0


def _non_negative(value: str) -> int:
    """Parse a UID or GID."""
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be zero or more")
    return number


def register(tasks: SubParsers[argparse.ArgumentParser]) -> None:
    """Add the ``render`` task."""
    parser = tasks.add_parser(
        "render",
        help="write crewdash.yaml, the Compose .env and overrides, claude.env",
        description=__doc__.split("\n\n", 1)[0] if __doc__ else None,
    )
    parser.add_argument("--host-data-home", required=True, metavar="PATH")
    parser.add_argument("--uid", required=True, type=_non_negative)
    parser.add_argument("--gid", required=True, type=_non_negative)
    parser.add_argument("--image", default=DEFAULT_IMAGE, metavar="REF")
    parser.add_argument("--workspace", action="append", metavar="PATH")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--transcripts", metavar="PATH")
    group.add_argument("--no-transcripts", action="store_true")
    parser.add_argument("--ports", metavar="SPEC")
    parser.add_argument("--project", default=DEFAULT_PROJECT, metavar="NAME")
    parser.add_argument("--source", default=str(source_root()), metavar="DIR")
    parser.add_argument("--data-home", default=str(data_home_from_env()), metavar="DIR")
    parser.set_defaults(func=run)
