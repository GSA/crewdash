"""Shared settings model for every crew-dash service.

Settings come from three layers, each later layer winning over the earlier ones:

1. the defaults declared on the dataclasses below;
2. the YAML file ``crewdash.yaml`` (``$CREWDASH_CONFIG`` when set, otherwise
   ``$CREWDASH_HOME/crewdash.yaml``);
3. ``CREWDASH_*`` environment variables (see ``ENV_VARS``).

The content switches are read from the YAML file only. No environment variable
can turn content storage on, so a stray variable in a container cannot change
the default that keeps every ``content`` column empty.

This module holds the model and its loader and nothing else. It depends only on
the standard library and PyYAML.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import Field, dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Final

import yaml

INTAKE_PORT: Final[int] = 8503
"""Fixed hook intake port: the plugin's HTTP hook URL takes no variables."""

CONFIG_FILE_NAME: Final[str] = "crewdash.yaml"
DEFAULT_DATA_HOME: Final[str] = "~/.crewdash"
DEFAULT_TRANSCRIPTS_DIR: Final[str] = "~/.claude/projects"
DEFAULT_BIND_HOST: Final[str] = "127.0.0.1"
STAMP_KEYS: Final[frozenset[str]] = frozenset({"created", "updated", "as_of"})
"""Top-level stamp keys the temporal policy allows in the YAML file; ignored."""

ENV_VARS: Final[tuple[str, ...]] = (
    "CREWDASH_HOME",
    "CREWDASH_CONFIG",
    "CREWDASH_WORKSPACE",
    "CREWDASH_TRANSCRIPTS",
    "CREWDASH_BIND_HOST",
    "CREWDASH_ALLOWED_HOSTS",
    "CREWDASH_PORT_UI",
    "CREWDASH_PORT_API",
    "CREWDASH_PORT_OTLP_GRPC",
    "CREWDASH_PORT_OTLP_HTTP",
    "CREWDASH_PORT_INTAKE",
    "CREWDASH_RETENTION_HOT_DAYS",
    "CREWDASH_CH_HOST",
    "CREWDASH_CH_HTTP_PORT",
    "CREWDASH_CH_DATABASE",
)
"""Every environment variable the loader reads. None of them sets content."""


class ConfigError(ValueError):
    """Raised when ``crewdash.yaml`` or the environment holds an invalid setting."""


@dataclass(frozen=True)
class Ports:
    """Ports published on ``127.0.0.1``; the intake port cannot change."""

    ui: int = 8501
    api: int = 8502
    otlp_grpc: int = 4317
    otlp_http: int = 4318
    intake: int = INTAKE_PORT


@dataclass(frozen=True)
class Retention:
    """Retention in days for the tiers that expire.

    The Ledger, ``agg_daily``, Detections, and Audit archive tiers are indefinite
    and have no setting. ``hot_days`` covers the OTel exporter tables, hook events,
    transcript metadata, and pipeline health; ``rollup_hourly_days`` covers
    ``agg_hourly``, ``sessions``, and ``agent_links``.
    """

    hot_days: int = 30
    rollup_hourly_days: int = 400
    backups_keep: int = 8


@dataclass(frozen=True)
class IngestSettings:  # pylint: disable=too-many-instance-attributes
    """Polling intervals and limits for the ``ingest`` and ``intake`` services.

    The intervals follow the Architecture's near-real-time table. The depth and
    size limits are design defaults, tunable in ``crewdash.yaml``.
    """

    hooks_seconds: float = 1.0
    ledger_seconds: float = 2.0
    runrecord_seconds: float = 2.0
    transcripts_seconds: float = 2.0
    canary_seconds: float = 60.0
    lineage_window_seconds: float = 5.0
    discovery_max_depth: int = 4
    max_record_bytes: int = 1048576


@dataclass(frozen=True)
class ContentSwitches:
    """Named per-source switches for ``content``-class fields; all off by default."""

    hooks: bool = False
    transcripts: bool = False
    otel: bool = False


@dataclass(frozen=True)
class StoreSettings:
    """ClickHouse connection settings, reachable on the backend network only.

    ``http_port`` is ClickHouse's HTTP interface port (unverified). Each user's password is the Compose secret file
    ``<secrets_dir>/<user>``.
    """

    host: str = "clickhouse"
    http_port: int = 8123
    database: str = "crewdash"
    reader_user: str = "crewdash_reader"
    writer_user: str = "crewdash_writer"
    ack_user: str = "crewdash_ack"
    secrets_dir: str = "/run/secrets"


@dataclass(frozen=True)
class AlertBudget:
    """Pushed-alert budget."""

    max_pushed_per_day: int = 5
    medium_pushed_per_day: int = 3


def _default_data_home() -> Path:
    """Return the default data home, expanded for the current user."""
    return Path(DEFAULT_DATA_HOME).expanduser()


def _default_transcripts_dir() -> Path:
    """Return the default Claude Code transcripts directory."""
    return Path(DEFAULT_TRANSCRIPTS_DIR).expanduser()


@dataclass(frozen=True)
class Settings:  # pylint: disable=too-many-instance-attributes
    """The settings every crew-dash service shares.

    ``bind_host`` is the address services listen on inside their container. It
    defaults to loopback; the Compose file sets ``CREWDASH_BIND_HOST`` for the
    services that publish a port. ``allowed_hosts`` is the API's Host-header
    allowlist.
    """

    data_home: Path = field(default_factory=_default_data_home)
    workspace_roots: tuple[Path, ...] = ()
    transcripts_dir: Path | None = field(default_factory=_default_transcripts_dir)
    bind_host: str = DEFAULT_BIND_HOST
    allowed_hosts: tuple[str, ...] = ("127.0.0.1", "localhost")
    ports: Ports = field(default_factory=Ports)
    retention: Retention = field(default_factory=Retention)
    ingest: IngestSettings = field(default_factory=IngestSettings)
    content: ContentSwitches = field(default_factory=ContentSwitches)
    store: StoreSettings = field(default_factory=StoreSettings)
    alerts: AlertBudget = field(default_factory=AlertBudget)


_SCALARS: Final[dict[str, type[object]]] = {
    "int": int,
    "float": float,
    "bool": bool,
    "str": str,
}
_SECTIONS: Final[frozenset[str]] = frozenset(
    {"ports", "retention", "ingest", "content", "store", "alerts"}
)
_TOP_LEVEL_SCALARS: Final[frozenset[str]] = frozenset(
    {"data_home", "workspace_roots", "transcripts_dir", "bind_host", "allowed_hosts"}
)


def _coerce(where: str, value: object, expected: type[object]) -> Any:
    """Check one YAML scalar against its declared type and return it."""
    if expected is bool:
        if isinstance(value, bool):
            return value
    elif expected is int:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    elif expected is float:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    elif isinstance(value, str):
        return value
    raise ConfigError(f"{where} must be {expected.__name__}, got {value!r}")


def _section(name: str, raw: object, spec: tuple[Field[Any], ...]) -> dict[str, Any]:
    """Validate one YAML section against a dataclass's fields."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{name} must be a mapping")
    known = {item.name: _SCALARS[str(item.type)] for item in spec}
    unknown = sorted(str(key) for key in raw if key not in known)
    if unknown:
        raise ConfigError(f"unknown key(s) in {name}: {', '.join(unknown)}")
    return {
        str(key): _coerce(f"{name}.{key}", value, known[str(key)])
        for key, value in raw.items()
    }


def _string_list(where: str, raw: object) -> tuple[str, ...]:
    """Validate a YAML list of strings."""
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ConfigError(f"{where} must be a list of strings")
    return tuple(raw)


def _read_yaml(path: Path) -> dict[str, Any]:
    """Read ``crewdash.yaml`` and return its top-level mapping."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must hold a mapping at the top level")
    return data


def _from_mapping(raw: Mapping[str, Any]) -> Settings:
    """Build settings from the YAML mapping, rejecting unknown keys."""
    allowed = _SECTIONS | _TOP_LEVEL_SCALARS | STAMP_KEYS
    unknown = sorted(str(key) for key in raw if key not in allowed)
    if unknown:
        raise ConfigError(f"unknown top-level key(s): {', '.join(unknown)}")
    base = Settings()
    transcripts_raw = raw.get("transcripts_dir", base.transcripts_dir)
    if transcripts_raw is not None and not isinstance(transcripts_raw, (str, Path)):
        raise ConfigError("transcripts_dir must be a string or null")
    return Settings(
        data_home=Path(
            _coerce("data_home", raw.get("data_home", str(base.data_home)), str)
        ).expanduser(),
        workspace_roots=tuple(
            Path(item).expanduser()
            for item in _string_list("workspace_roots", raw.get("workspace_roots"))
        ),
        transcripts_dir=(
            None if transcripts_raw is None else Path(transcripts_raw).expanduser()
        ),
        bind_host=_coerce("bind_host", raw.get("bind_host", base.bind_host), str),
        allowed_hosts=(
            _string_list("allowed_hosts", raw["allowed_hosts"])
            if "allowed_hosts" in raw
            else base.allowed_hosts
        ),
        ports=Ports(**_section("ports", raw.get("ports"), fields(Ports))),
        retention=Retention(
            **_section("retention", raw.get("retention"), fields(Retention))
        ),
        ingest=IngestSettings(
            **_section("ingest", raw.get("ingest"), fields(IngestSettings))
        ),
        content=ContentSwitches(
            **_section("content", raw.get("content"), fields(ContentSwitches))
        ),
        store=StoreSettings(
            **_section("store", raw.get("store"), fields(StoreSettings))
        ),
        alerts=AlertBudget(
            **_section("alerts", raw.get("alerts"), fields(AlertBudget))
        ),
    )


def _env_int(env: Mapping[str, str], name: str) -> int | None:
    """Return an integer environment variable, or None when unset or empty."""
    value = env.get(name, "")
    if value == "":
        return None
    try:
        return int(value)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {value!r}") from exc


def _apply_env(settings: Settings, env: Mapping[str, str]) -> Settings:
    """Overlay ``CREWDASH_*`` environment variables; content is never read here."""
    changes: dict[str, Any] = {}
    if env.get("CREWDASH_HOME"):
        changes["data_home"] = Path(env["CREWDASH_HOME"]).expanduser()
    if env.get("CREWDASH_WORKSPACE"):
        changes["workspace_roots"] = tuple(
            Path(item).expanduser()
            for item in env["CREWDASH_WORKSPACE"].split(os.pathsep)
            if item
        )
    if env.get("CREWDASH_TRANSCRIPTS"):
        changes["transcripts_dir"] = Path(env["CREWDASH_TRANSCRIPTS"]).expanduser()
    if env.get("CREWDASH_BIND_HOST"):
        changes["bind_host"] = env["CREWDASH_BIND_HOST"]
    if env.get("CREWDASH_ALLOWED_HOSTS"):
        changes["allowed_hosts"] = tuple(
            item.strip() for item in env["CREWDASH_ALLOWED_HOSTS"].split(",") if item
        )
    port_env = {
        "ui": "CREWDASH_PORT_UI",
        "api": "CREWDASH_PORT_API",
        "otlp_grpc": "CREWDASH_PORT_OTLP_GRPC",
        "otlp_http": "CREWDASH_PORT_OTLP_HTTP",
        "intake": "CREWDASH_PORT_INTAKE",
    }
    port_changes = {
        key: value
        for key, name in port_env.items()
        if (value := _env_int(env, name)) is not None
    }
    if port_changes:
        changes["ports"] = replace(settings.ports, **port_changes)
    hot_days = _env_int(env, "CREWDASH_RETENTION_HOT_DAYS")
    if hot_days is not None:
        changes["retention"] = replace(settings.retention, hot_days=hot_days)
    store_changes: dict[str, Any] = {}
    if env.get("CREWDASH_CH_HOST"):
        store_changes["host"] = env["CREWDASH_CH_HOST"]
    ch_port = _env_int(env, "CREWDASH_CH_HTTP_PORT")
    if ch_port is not None:
        store_changes["http_port"] = ch_port
    if env.get("CREWDASH_CH_DATABASE"):
        store_changes["database"] = env["CREWDASH_CH_DATABASE"]
    if store_changes:
        changes["store"] = replace(settings.store, **store_changes)
    return replace(settings, **changes) if changes else settings


def _validate(settings: Settings) -> Settings:
    """Reject the few values no service can run with."""
    if settings.ports.intake != INTAKE_PORT:
        raise ConfigError(
            f"ports.intake is fixed at {INTAKE_PORT}: the hook URL takes no variables"
        )
    for name in ("ui", "api", "otlp_grpc", "otlp_http"):
        port = getattr(settings.ports, name)
        if not 1 <= port <= 65535:
            raise ConfigError(f"ports.{name} must be within 1-65535, got {port}")
    if settings.retention.hot_days < 1 or settings.retention.rollup_hourly_days < 1:
        raise ConfigError("retention days must be at least 1")
    return settings


def config_path(environ: Mapping[str, str] | None = None) -> Path:
    """Return the path of ``crewdash.yaml`` the loader reads by default."""
    env = os.environ if environ is None else environ
    if env.get("CREWDASH_CONFIG"):
        return Path(env["CREWDASH_CONFIG"]).expanduser()
    home = Path(env.get("CREWDASH_HOME") or DEFAULT_DATA_HOME).expanduser()
    return home / CONFIG_FILE_NAME


def load_settings(
    path: Path | None = None, environ: Mapping[str, str] | None = None
) -> Settings:
    """Load settings from defaults, ``crewdash.yaml``, and the environment.

    An explicit ``path`` must exist; the default path may be absent, in which
    case the defaults and the environment apply.
    """
    env = os.environ if environ is None else environ
    if path is not None:
        if not path.is_file():
            raise ConfigError(f"config file not found: {path}")
        raw = _read_yaml(path)
    else:
        default = config_path(env)
        raw = _read_yaml(default) if default.is_file() else {}
    return _validate(_apply_env(_from_mapping(raw), env))
