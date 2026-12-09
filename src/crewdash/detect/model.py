"""Row shapes the detectors read and the findings they return.

Every dataclass below mirrors the meta columns of one store table
(``contracts/ddl``) that the detection rules list in their ``inputs``. The
store loader (``crewdash.detect.store``) fills them from ClickHouse; tests fill
them from the synthetic fixtures. A detector never sees a content column: the
loader passes only the *names* of content columns that are non-NULL
(``HookEvent.content_present``), so DET-07 can report presence without values.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import InitVar, dataclass, field
from datetime import UTC, date, datetime
from typing import Any, Final

from crewdash.common import columns
from crewdash.common.stamps import parse_iso_utc

GateKey = tuple[str, str, str]
"""A ledger gate's identity: (step, node, batch_index)."""

SCOPE_FIELDS: Final[tuple[str, ...]] = columns.SCOPE_COLUMNS
"""project, workflow, run_id, run_key, session_id, agent_id."""

SUBAGENT_TOOLS: Final[frozenset[str]] = frozenset({"Agent", "Task"})
"""The sub-agent tool: ``Agent`` since v2.1.63, ``Task`` still an alias."""

TOOL_EVENTS: Final[frozenset[str]] = frozenset(
    {"PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionDenied"}
)

JsonValue = str | int | float | bool | None
ParamValue = JsonValue | Sequence[JsonValue]
"""An evidence parameter: a JSON scalar or a sequence of them (covariant)."""


def parse_ts(value: object) -> datetime | None:
    """Parse an ISO 8601 UTC stamp; date-only, ``unknown`` and junk give None."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if not isinstance(value, str) or len(value) < 19 or value[10] not in "T ":
        return None
    text = value.strip().replace(" ", "T", 1)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    head, dot, tail = text.partition(".")
    if dot:
        digits = ""
        rest = tail
        while rest and rest[0].isdigit():
            digits += rest[0]
            rest = rest[1:]
        text = f"{head}.{(digits + '000000')[:6]}{rest}"
    return parse_iso_utc(text)


def iso(value: datetime) -> str:
    """Return a UTC stamp with milliseconds, as the detections table stores."""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + (
        f"{value.microsecond // 1000:03d}Z"
    )


def sha256_hex(*parts: str) -> str:
    """Return SHA-256 hex over ``parts`` joined by U+001F."""
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def canonical_tool(name: str) -> str:
    """Map the sub-agent tool alias ``Task`` onto ``Agent``; other names pass."""
    return "Agent" if name in SUBAGENT_TOOLS else name


@dataclass(frozen=True)
class HookEvent:  # pylint: disable=too-many-instance-attributes
    """Meta columns of one ``hook_events`` row."""

    event_id: str
    ts: datetime
    hook_event_name: str
    session_id: str
    prompt_id: str = ""
    cwd: str = ""
    permission_mode: str = ""
    agent_id: str = ""
    agent_type: str = ""
    tool_name: str = ""
    tool_use_id: str = ""
    mcp_server: str = ""
    duration_ms: int | None = None
    stop_error: str = ""
    config_source: str = ""
    tool_input_sha256: str = ""
    target_path_sha256: str = ""
    injection_flag: int = 0
    injection_pattern_ids: tuple[str, ...] = ()
    sensitive_path_flag: int = 0
    sensitive_rule_ids: tuple[str, ...] = ()
    settings_path_flag: int = 0
    secret_pattern_ids: tuple[str, ...] = ()
    content_present: tuple[str, ...] = ()
    ingested_at: datetime | None = None


@dataclass(frozen=True)
class OtelLog:
    """One ``otel_logs`` record: event name, session, and attribute maps."""

    event_id: str
    ts: datetime
    event_name: str
    session_id: str
    attributes: Mapping[str, str] = field(default_factory=dict)
    resource: Mapping[str, str] = field(default_factory=dict)

    def attr(self, key: str) -> str:
        """Return one record attribute, or '' when absent."""
        return self.attributes.get(key, "")

    def number(self, key: str) -> float:
        """Return a numeric record attribute, or 0.0 when absent or not numeric."""
        try:
            return float(self.attributes.get(key, "") or 0.0)
        except ValueError:
            return 0.0


@dataclass(frozen=True)
class Span:
    """One ``otel_traces`` span."""

    event_id: str
    name: str
    start: datetime
    end: datetime
    session_id: str
    attributes: Mapping[str, str] = field(default_factory=dict)
    resource: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class LedgerLine:  # pylint: disable=too-many-instance-attributes
    """Meta columns of one ``ledger_events`` row (valid or not)."""

    event_id: str
    run_key: str
    project: str
    workflow: str
    run_id: str
    line_no: int
    ts: str
    ts_parsed: datetime | None
    level: str
    step: str
    event: str
    node: str = ""
    valid: bool = True
    invalid_reasons: tuple[str, ...] = ()
    message: str = ""
    detail: str = ""
    ingested_at: datetime | None = None

    def detail_object(self) -> dict[str, Any]:
        """Return the parsed detail object, or {} when absent or not an object."""
        if not self.detail:
            return {}
        try:
            parsed = json.loads(self.detail)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}


@dataclass(frozen=True)
class RunRecord:  # pylint: disable=too-many-instance-attributes
    """Meta columns of one ``run_records`` snapshot."""

    event_id: str
    run_key: str
    project: str
    workflow: str
    run_id: str
    content_sha256: str
    document: str
    ingested_at: datetime
    after_run_end: int = 0

    def parsed(self) -> dict[str, Any]:
        """Return the run.json document, or {} when it does not parse."""
        try:
            value = json.loads(self.document)
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}


@dataclass(frozen=True)
class RunInfo:  # pylint: disable=too-many-instance-attributes
    """Meta columns of one ``runs_index`` row."""

    run_key: str
    project: str
    workflow: str
    run_id: str
    status: str
    started: datetime | None = None
    ended: datetime | None = None
    agents_cap: int | None = None
    last_event_at: datetime | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    retries: int = 0
    errors: int = 0
    steps_done: int = 0


@dataclass(frozen=True)
class SessionInfo:  # pylint: disable=too-many-instance-attributes
    """Meta columns of one ``sessions`` row."""

    session_id: str
    project: str = ""
    workflow: str = ""
    run_id: str = ""
    run_key: str = ""
    cwd: str = ""
    started_at: datetime | None = None
    ended_at: datetime | None = None
    last_event_at: datetime | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0


@dataclass(frozen=True, kw_only=True)
class HealthReading:
    """One ``pipeline_health`` reading: which check, when, and its outcome.

    Built by keyword only, so the field order is free.
    """

    component: str
    check_name: str
    observed_at: datetime
    status: str
    value: float | None
    unit: str
    detail: str


@dataclass(frozen=True)
class ToolDaily:
    """One ``agg_tool_daily`` row."""

    day: date
    project: str
    workflow: str
    tool_name: str
    tool_calls: int


@dataclass(frozen=True)
class ToolCall:
    """One tool call, from a PreToolUse hook or, without hooks, an OTel record.

    Calls are listed per session (``Dataset.tool_calls``), so the session id
    is the caller's key rather than a field.
    """

    ts: datetime
    tool_name: str
    args_hash: str
    agent_id: str
    event_id: str
    prompt_id: str = ""
    failed: bool = False


@dataclass
class Finding:  # pylint: disable=too-many-instance-attributes
    """One detection before it becomes a ``detections`` row.

    ``key`` distinguishes findings of one rule; together with the rule id it
    fixes ``finding_uid``, so re-evaluating the same evidence yields the same
    finding instead of a new one. Titles and messages hold meta values only.
    """

    rule_id: str
    key: str
    message: str
    severity: str
    first_seen: datetime
    last_seen: datetime
    count: int = 1
    project: str = ""
    workflow: str = ""
    run_id: str = ""
    run_key: str = ""
    session_id: str = ""
    agent_id: str = ""
    event_ids: list[str] = field(default_factory=list)
    tables: list[str] = field(default_factory=list)
    params: dict[str, ParamValue] = field(default_factory=dict)
    scope: InitVar[Mapping[str, str] | None] = None

    def __post_init__(self, scope: Mapping[str, str] | None) -> None:
        """Fill empty scope fields (project ... agent_id) from ``scope``."""
        if not scope:
            return
        for name in SCOPE_FIELDS:
            if not getattr(self, name) and scope.get(name):
                setattr(self, name, scope[name])

    @property
    def finding_uid(self) -> str:
        """Return the SHA-256 identity of this finding."""
        return sha256_hex("crewdash.detect", self.rule_id, self.key)


@dataclass(frozen=True)
class ContentFlags:
    """The crewdash.yaml content switches as the detectors see them."""

    hooks: bool = False
    transcripts: bool = False
    otel: bool = False


@dataclass
class Dataset:  # pylint: disable=too-many-instance-attributes
    """Everything one tier run may read, already windowed by the loader."""

    now: datetime
    hooks: list[HookEvent] = field(default_factory=list)
    logs: list[OtelLog] = field(default_factory=list)
    spans: list[Span] = field(default_factory=list)
    ledger: list[LedgerLine] = field(default_factory=list)
    run_records: list[RunRecord] = field(default_factory=list)
    runs: list[RunInfo] = field(default_factory=list)
    sessions: list[SessionInfo] = field(default_factory=list)
    health: list[HealthReading] = field(default_factory=list)
    tool_daily: list[ToolDaily] = field(default_factory=list)
    transcript_content_rows: list[str] = field(default_factory=list)
    content: ContentFlags = field(default_factory=ContentFlags)
    _cache: dict[str, Any] = field(default_factory=dict, repr=False)

    def _memo(self, name: str, build: Any) -> Any:
        """Return a cached derived index, building it once."""
        if name not in self._cache:
            self._cache[name] = build()
        return self._cache[name]

    def hooks_by_session(self) -> dict[str, list[HookEvent]]:
        """Return hook events per session in time order."""

        def build() -> dict[str, list[HookEvent]]:
            out: dict[str, list[HookEvent]] = defaultdict(list)
            for event in sorted(self.hooks, key=lambda e: (e.ts, e.event_id)):
                out[event.session_id].append(event)
            return dict(out)

        result: dict[str, list[HookEvent]] = self._memo("hooks_by_session", build)
        return result

    def logs_by_session(self) -> dict[str, list[OtelLog]]:
        """Return OTel log records per session in time order."""

        def build() -> dict[str, list[OtelLog]]:
            out: dict[str, list[OtelLog]] = defaultdict(list)
            for record in sorted(self.logs, key=lambda r: (r.ts, r.event_id)):
                out[record.session_id].append(record)
            return dict(out)

        result: dict[str, list[OtelLog]] = self._memo("logs_by_session", build)
        return result

    def ledger_by_run(self) -> dict[str, list[LedgerLine]]:
        """Return ledger lines per run in line order."""

        def build() -> dict[str, list[LedgerLine]]:
            out: dict[str, list[LedgerLine]] = defaultdict(list)
            for line in sorted(self.ledger, key=lambda e: (e.run_key, e.line_no)):
                out[line.run_key].append(line)
            return dict(out)

        result: dict[str, list[LedgerLine]] = self._memo("ledger_by_run", build)
        return result

    def records_by_run(self) -> dict[str, list[RunRecord]]:
        """Return run-record snapshots per run, oldest first."""

        def build() -> dict[str, list[RunRecord]]:
            out: dict[str, list[RunRecord]] = defaultdict(list)
            for rec in sorted(self.run_records, key=lambda r: r.ingested_at):
                out[rec.run_key].append(rec)
            return dict(out)

        result: dict[str, list[RunRecord]] = self._memo("records_by_run", build)
        return result

    def run_document(self, run_key: str) -> dict[str, Any]:
        """Return the newest run.json document of a run, or {}."""
        records = self.records_by_run().get(run_key, [])
        return records[-1].parsed() if records else {}

    def run(self, run_key: str) -> RunInfo | None:
        """Return the runs_index row of a run."""
        index: dict[str, RunInfo] = self._memo(
            "runs", lambda: {r.run_key: r for r in self.runs}
        )
        return index.get(run_key)

    def session(self, session_id: str) -> SessionInfo | None:
        """Return the sessions row of a session."""
        index: dict[str, SessionInfo] = self._memo(
            "sessions", lambda: {s.session_id: s for s in self.sessions}
        )
        return index.get(session_id)

    def session_ids(self) -> list[str]:
        """Return every session seen in hooks, logs, spans, or sessions."""
        seen = {s.session_id for s in self.sessions}
        seen.update(self.hooks_by_session())
        seen.update(self.logs_by_session())
        seen.update(s.session_id for s in self.spans)
        return sorted(item for item in seen if item)

    def scope_key(self, session_id: str) -> tuple[str, str]:
        """Return the (project, workflow) baseline scope of a session.

        Attributed sessions use their run's project and workflow; unattributed
        ones fall back to a hash of their working directory, so sessions of one
        project folder share a baseline without a path entering any finding.
        """
        info = self.session(session_id)
        if info is not None and (info.project or info.workflow):
            return (info.project, info.workflow)
        cwd = info.cwd if info is not None else ""
        if not cwd:
            events = self.hooks_by_session().get(session_id, [])
            cwd = next((e.cwd for e in events if e.cwd), "")
        return ("cwd", sha256_hex(cwd)[:16] if cwd else "")

    def session_start(self, session_id: str) -> datetime | None:
        """Return the first event time of a session from any source."""
        times: list[datetime] = []
        info = self.session(session_id)
        if info is not None and info.started_at is not None:
            times.append(info.started_at)
        hooks = self.hooks_by_session().get(session_id)
        if hooks:
            times.append(hooks[0].ts)
        logs = self.logs_by_session().get(session_id)
        if logs:
            times.append(logs[0].ts)
        return min(times) if times else None

    def tool_calls(self, session_id: str) -> list[ToolCall]:
        """Return a session's tool calls in time order.

        PreToolUse hook events are the primary source (``tool_input_sha256`` is
        the args hash). A session without hook tool events falls back to OTel
        ``tool_result`` records, whose args hash is the collector's
        ``tool_input_sha256`` or ``tool_parameters_sha256`` when present.
        """
        cache: dict[str, list[ToolCall]] = self._memo("tool_calls", dict)
        if session_id in cache:
            return cache[session_id]
        hooks = self.hooks_by_session().get(session_id, [])
        failed_ids = {
            e.tool_use_id
            for e in hooks
            if e.hook_event_name == "PostToolUseFailure" and e.tool_use_id
        }
        calls = [
            ToolCall(
                ts=e.ts,
                tool_name=e.tool_name,
                args_hash=e.tool_input_sha256,
                agent_id=e.agent_id,
                event_id=e.event_id,
                prompt_id=e.prompt_id,
                failed=e.tool_use_id in failed_ids,
            )
            for e in hooks
            if e.hook_event_name == "PreToolUse" and e.tool_name
        ]
        if not calls:
            for record in self.logs_by_session().get(session_id, []):
                if record.event_name != "tool_result" or not record.attr("tool_name"):
                    continue
                calls.append(
                    ToolCall(
                        ts=record.ts,
                        tool_name=record.attr("tool_name"),
                        args_hash=record.attr("tool_input_sha256")
                        or record.attr("tool_parameters_sha256"),
                        agent_id=record.attr("agent_id"),
                        event_id=record.event_id,
                        prompt_id=record.attr("prompt.id"),
                        failed=record.attr("success").lower() == "false",
                    )
                )
        cache[session_id] = calls
        return calls


def sessions_by_scope(
    ds: Dataset, need_calls: bool = False
) -> dict[tuple[str, str], list[tuple[datetime, str]]]:
    """Return (session start, session id) pairs per baseline scope.

    Sessions without a start are left out; with ``need_calls`` so are sessions
    without tool calls. Pairs keep ``ds.session_ids()`` order.
    """
    by_scope: dict[tuple[str, str], list[tuple[datetime, str]]] = defaultdict(list)
    for session_id in ds.session_ids():
        start = ds.session_start(session_id)
        if start is not None and (not need_calls or ds.tool_calls(session_id)):
            by_scope[ds.scope_key(session_id)].append((start, session_id))
    return by_scope


def gate_events(lines: Iterable[LedgerLine]) -> Iterator[tuple[LedgerLine, GateKey]]:
    """Yield each gate_requested or gate_resolved line with its gate key.

    The key's node and batch index come from the line's detail object, the
    node falling back to the line's own ``node`` column.
    """
    for line in lines:
        if line.event not in ("gate_requested", "gate_resolved"):
            continue
        detail = line.detail_object()
        yield line, (
            line.step,
            str(detail.get("node", line.node)),
            str(detail.get("batch_index", "")),
        )


def run_attribution(ds: Dataset, session_id: str) -> dict[str, str]:
    """Return the project, workflow, run id, and run key of a session."""
    info = ds.session(session_id)
    if info is None:
        return {"project": "", "workflow": "", "run_id": "", "run_key": ""}
    return {
        "project": info.project,
        "workflow": info.workflow,
        "run_id": info.run_id,
        "run_key": info.run_key,
    }


def run_scope(run: RunInfo | None) -> dict[str, str]:
    """Return the finding scope fields of a run."""
    if run is None:
        return {"project": "", "workflow": "", "run_id": "", "run_key": ""}
    return {
        "project": run.project,
        "workflow": run.workflow,
        "run_id": run.run_id,
        "run_key": run.run_key,
    }


def evidence_ids(items: Iterable[str], limit: int = 100) -> list[str]:
    """Return unique SHA-256 evidence ids in first-seen order, capped."""
    out: list[str] = []
    for item in items:
        if len(item) == 64 and item not in out:
            out.append(item)
        if len(out) >= limit:
            break
    return out


def bounds(times: Sequence[datetime], now: datetime) -> tuple[datetime, datetime]:
    """Return (first, last) of evidence times, or (now, now) when empty."""
    if not times:
        return (now, now)
    return (min(times), max(times))
