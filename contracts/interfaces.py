"""Shared seams of crew-dash: Protocols, record shapes, keys, and entry points.

* ``Queries`` and ``AckWriter`` are implemented by ``crewdash.queries``; ``Graphs``
  by ``crewdash.graphs``. The api and ui call only these, and the ui
  tests against a fake that implements them.
* Every ``TypedDict`` below is named after a component in
  ``contracts/api.openapi.yaml`` (or a definition in ``contracts/graph.schema.json``)
  and has exactly that schema's properties.
* ``derive_key``, ``derive_event_id``, and ``content_twin`` fix the byte-level
  rules that more than one component must apply identically.
* ``SVC_*`` and ``ADMIN_TASKS`` name the ``crewdash-svc`` entry points listed in
  ``contracts/cli.yaml``.

The module uses the standard library only, so it can be imported by path.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any, Final, Literal, Protocol, TypedDict

# --------------------------------------------------------------------------
# crewdash-svc entry points (contracts/cli.yaml)
# --------------------------------------------------------------------------

SVC_EXECUTABLE: Final[str] = "crewdash-svc"
SVC_MAIN_MODULE: Final[str] = "crewdash.svc"
SVC_INGEST: Final[str] = "ingest"
SVC_INTAKE: Final[str] = "intake"
SVC_SEALER: Final[str] = "sealer"
SVC_DETECT: Final[str] = "detect"
SVC_API: Final[str] = "api"
SVC_UI: Final[str] = "ui"
SVC_MIGRATE: Final[str] = "migrate"
SVC_ADMIN: Final[str] = "admin"

SVC_ENTRY_POINTS: Final[tuple[str, ...]] = (
    SVC_INGEST,
    SVC_INTAKE,
    SVC_SEALER,
    SVC_DETECT,
    SVC_API,
    SVC_UI,
    SVC_MIGRATE,
    SVC_ADMIN,
)
"""Order in which ``crewdash.svc`` calls each module's ``register(subparsers)``."""

SVC_MODULES: Final[Mapping[str, str]] = {
    SVC_INGEST: "crewdash.ingest",
    SVC_INTAKE: "crewdash.intake",
    SVC_SEALER: "crewdash.audit",
    SVC_DETECT: "crewdash.detect",
    SVC_API: "crewdash.serve",
    SVC_UI: "crewdash.ui",
    SVC_MIGRATE: "crewdash.store",
    SVC_ADMIN: "crewdash.admin",
}
"""Package whose ``register(subparsers)`` adds each entry point."""

ADMIN_TASKS: Final[tuple[str, ...]] = (
    "render",
    "secrets",
    "checks",
    "doctor",
    "backfill",
    "backup",
    "restore",
    "audit-verify",
    "client-token",
)
"""Tasks of ``crewdash-svc admin <task>``, run by the one-shot ``admin`` service."""

ADMIN_TASK_MODULES: Final[Mapping[str, str]] = {
    "render": "crewdash.admin.render",
    "secrets": "crewdash.admin.secrets",
    "checks": "crewdash.admin.checks",
    "doctor": "crewdash.admin.doctor",
    "backfill": "crewdash.ingest.backfill",
    "backup": "crewdash.store.backup",
    "restore": "crewdash.store.backup",
    "audit-verify": "crewdash.audit.verify",
    "client-token": "crewdash.admin.client_token",
}
"""Module whose ``register(subparsers)`` adds each admin task under ``admin``."""

# --------------------------------------------------------------------------
# Keys and hashes shared across components
# --------------------------------------------------------------------------

KEY_SEPARATOR: Final[str] = "\x1f"
KEY_HEX_CHARS: Final[int] = 16


def derive_key(*parts: str) -> str:
    """Return the first 16 hex characters of SHA-256 over ``parts`` joined by U+001F."""
    joined = KEY_SEPARATOR.join(parts).encode("utf-8")
    return hashlib.sha256(joined).hexdigest()[:KEY_HEX_CHARS]


def derive_workflow_key(project: str, workflow: str) -> str:
    """Return the URL-safe key of a workflow, which is unique per project."""
    return derive_key(project, workflow)


def derive_run_key(project: str, workflow: str, run_id: str) -> str:
    """Return the URL-safe key of a run keyed by (project, workflow, run_id)."""
    return derive_key(project, workflow, run_id)


def derive_event_id(source: str, stream: str, position: int | str, raw: bytes) -> str:
    """Return the deterministic ``event_id`` of one stored source record.

    SHA-256 hex over ``source``, the source path or stream name, and the line
    number or record ID, each followed by U+001F, then the raw line bytes. A
    replay of the same bytes at the same position yields the same ID.
    """
    head = "".join(f"{part}{KEY_SEPARATOR}" for part in (source, stream, str(position)))
    return hashlib.sha256(head.encode("utf-8") + raw).hexdigest()


def normalize_for_hash(value: object) -> bytes:
    """Return the normalized bytes a ``hash``-class twin is computed over.

    Strings hash as their UTF-8 bytes and bytes as given; any other JSON value
    hashes as compact JSON with sorted keys and unescaped Unicode.
    """
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode("utf-8")
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def content_twin(value: object) -> tuple[str, int]:
    """Return the (SHA-256 hex, byte length) twin of a content value.

    An absent value (``None``) gives ``("", 0)``.
    """
    if value is None:
        return ("", 0)
    data = normalize_for_hash(value)
    return (hashlib.sha256(data).hexdigest(), len(data))


# --------------------------------------------------------------------------
# Vocabularies
# --------------------------------------------------------------------------

LinkMethod = Literal["trace", "hook", "transcript", "inferred", "ambiguous"]
LINK_METHOD_RANK: Final[Mapping[str, int]] = {
    "ambiguous": 1,
    "inferred": 2,
    "transcript": 3,
    "hook": 4,
    "trace": 5,
}
"""Strength of each lineage source; a link is replaced only by a higher rank."""

Severity = Literal["info", "low", "medium", "high"]
SEVERITY_ID: Final[Mapping[str, int]] = {"info": 1, "low": 2, "medium": 3, "high": 4}
"""Detection severity to OCSF ``severity_id`` (unverified against OCSF 1.9.0)."""

GraphKind = Literal["declared", "observed", "session_tree", "services"]
RunGraphKind = Literal["declared", "observed"]
StreamType = Literal["detection", "run", "session", "health", "canary"]
JsonScalar = str | int | float | bool | None

# --------------------------------------------------------------------------
# Record shapes: one TypedDict per api.openapi.yaml component
# --------------------------------------------------------------------------

RunDocument = dict[str, Any]
"""A run.json-compatible document (contracts/upstream/run.schema.json)."""


class Health(TypedDict):
    """API liveness."""

    status: str
    version: str
    time: str


class Problem(TypedDict):
    """RFC 9457 problem details returned with every 4xx and 5xx."""

    type: str
    title: str
    status: int
    detail: str


class Totals(TypedDict):
    """Counters summed from ``agg_hourly`` (or ``agg_daily``) over a window."""

    runs_started: int
    runs_ended: int
    steps_done: int
    sessions_started: int
    agents_launched: int
    tool_calls: int
    tool_failures: int
    permission_denials: int
    api_requests: int
    api_errors: int
    errors: int
    retries: int
    gates_requested: int
    gate_wait_seconds: float
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    cost_usd: float
    active_seconds: float


class GroupTotals(Totals):
    """Totals for one group value (a model, an agent kind, or a workflow)."""

    group: str


class TrendPoint(TypedDict):
    """One run in a workflow's trend across runs."""

    run_key: str
    run_id: str
    started: str
    status: str
    duration_seconds: float | None
    steps_done: int
    retries: int
    errors: int
    agents_launched: int
    input_tokens: int
    output_tokens: int
    cost_usd: float


class RunSummary(TypedDict):
    """One row of ``runs_index``."""

    run_key: str
    workflow_key: str
    project: str
    workflow: str
    run_id: str
    run_number: int | None
    workflow_file: str
    workflow_title: str
    category: str
    status: str
    started: str
    ended: str | None
    duration_seconds: float | None
    steps_declared: int | None
    steps_done: int
    steps_total: int
    agents_launched: int
    agents_cap: int | None
    retries: int
    errors: int
    gates_requested: int
    gate_wait_seconds: float
    events_total: int
    events_invalid: int
    sessions_attributed: int
    input_tokens: int
    output_tokens: int
    cost_usd: float
    last_event_at: str | None
    has_run_record: bool


class SessionSummary(TypedDict):
    """One row of ``sessions``."""

    session_id: str
    project: str
    workflow: str
    run_id: str
    run_key: str
    attribution: str
    cwd: str
    git_branch: str
    claude_version: str
    main_model: str
    permission_mode: str
    started_at: str | None
    ended_at: str | None
    last_event_at: str
    state: str
    end_reason: str
    agents_launched: int
    agents_open: int
    tool_calls: int
    tool_failures: int
    permission_denials: int
    api_errors: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    cost_usd: float
    sources: list[str]


class Overview(TypedDict):
    """What is running now and today's totals."""

    generated_at: str
    running_runs: list[RunSummary]
    active_sessions: list[SessionSummary]
    active_session_count: int
    active_agent_count: int
    today: Totals


class Stats(TypedDict):
    """Cross-workflow statistics over a window."""

    since: str
    until: str
    totals: Totals
    by_model: list[GroupTotals]
    by_agent_kind: list[GroupTotals]
    by_workflow: list[GroupTotals]
    run_p50_seconds: float | None
    run_p95_seconds: float | None
    step_p50_seconds: float | None
    step_p95_seconds: float | None
    agents_cap_sum: int


class WorkflowSummary(TypedDict):
    """One workflow within one project."""

    workflow_key: str
    project: str
    workflow: str
    workflow_title: str
    category: str
    runs: int
    runs_running: int
    last_run_key: str
    last_run_status: str
    last_started: str


class WorkflowDetail(WorkflowSummary):
    """A workflow with its recent runs and trend across runs."""

    recent_runs: list[RunSummary]
    trend: list[TrendPoint]


class LedgerEvent(TypedDict):
    """One stored run-ledger line, valid or not."""

    event_id: str
    line_no: int
    ts: str
    level: str
    step: str
    event: str
    message: str
    detail: dict[str, Any] | None
    node: str
    valid: bool
    invalid_reasons: list[str]
    ts_out_of_order: bool
    ingested_at: str


class StepRow(TypedDict):
    """One declared or observed step of a run."""

    run_key: str
    step_id: str
    position: int
    name: str
    status: str
    declared: bool
    started: str | None
    ended: str | None
    duration_seconds: float | None
    nodes: list[str]
    retries: int
    agents_launched: int | None
    agents_cap: int | None
    agents_model: str | None
    batches: int
    gates_requested: int
    gate_wait_seconds: float
    events: int
    errors: int


class TimelineItem(TypedDict):
    """One bar of a step's agent and tool timeline."""

    kind: str
    item_id: str
    label: str
    node: str
    session_id: str
    agent_id: str
    tool_name: str
    started_at: str | None
    ended_at: str | None
    duration_seconds: float | None
    status: str


class StepTimeline(TypedDict):
    """A step's agent and tool timeline."""

    run_key: str
    step_id: str
    items: list[TimelineItem]


class Efficiency(TypedDict):
    """Run-efficiency figures."""

    run_key: str
    wall_seconds: float | None
    critical_path_seconds: float | None
    critical_path_share: float | None
    critical_path_steps: list[str]
    active_seconds: float
    gate_wait_seconds: float
    unattributed_seconds: float
    retry_amplification: float | None
    agents_launched: int
    agents_cap: int | None
    fan_out_peak: int
    computed_at: str


class AgentLink(TypedDict):
    """One sub-agent's lineage link."""

    session_id: str
    agent_id: str
    agent_type: str
    parent_agent_id: str
    spawn_tool_use_id: str
    candidate_tool_use_ids: list[str]
    link_method: LinkMethod
    spawned_at: str | None
    ended_at: str | None
    evidence_event_ids: list[str]


class ToolCall(TypedDict):
    """One tool call joined from PreToolUse and its closing hook event."""

    tool_use_id: str
    session_id: str
    agent_id: str
    tool_name: str
    started_at: str | None
    ended_at: str | None
    duration_seconds: float | None
    outcome: str
    tool_input_sha256: str
    tool_input_bytes: int
    tool_response_bytes: int
    injection_flag: bool
    sensitive_path_flag: bool


class Evidence(TypedDict):
    """Evidence pointers of a detection; never content."""

    event_ids: list[str]
    tables: list[str]
    params: dict[str, JsonScalar | list[JsonScalar]]


class Detection(TypedDict):
    """One row of ``detections`` (OCSF Detection Finding field names)."""

    finding_uid: str
    analytic_uid: str
    analytic_name: str
    finding_title: str
    message: str
    tier: int
    severity_id: int
    severity: str
    status_id: int
    status: str
    activity_id: int
    class_uid: int
    category_uid: int
    type_uid: int
    time: str
    first_seen_time: str
    last_seen_time: str
    count: int
    project: str
    workflow: str
    run_id: str
    run_key: str
    session_id: str
    agent_id: str
    push_decision: str
    evidence: Evidence
    acknowledged: bool
    acknowledged_at: str | None
    acknowledged_by: str


class SeverityCount(TypedDict):
    """How many detections of one severity match a summary's filters."""

    severity: str
    count: int
    open: int


class RuleCount(TypedDict):
    """How many detections of one rule match a summary's filters."""

    analytic_uid: str
    analytic_name: str
    severity: str
    count: int
    open: int
    pushed: int


class DetectionSummary(TypedDict):
    """Counts over every detection that matches the filters, not a page of them.

    ``severities`` lists the four severities, most severe first, zeros
    included; ``rules`` lists each rule with findings, most severe and most
    numerous first.
    """

    total: int
    open: int
    severities: list[SeverityCount]
    rules: list[RuleCount]
    last_seen: str | None
    """The newest ``last_seen_time`` of the matching detections: with the
    counts, a cheap sign that the list behind them has not changed."""


class AckRequest(TypedDict, total=False):
    """Body of the acknowledge call; every key is optional."""

    acknowledged_by: str


class CatalogRule(TypedDict):
    """One row of ``detections_catalog``."""

    analytic_uid: str
    title: str
    tier: int
    severity: str
    severity_id: int
    rule_status: str
    schedule_kind: str
    every_seconds: int | None
    inputs: list[str]
    params: dict[str, Any]
    refs: list[str]
    budget_route: str
    max_per_day: int | None
    rule_sha256: str
    loaded_at: str


class HealthCheck(TypedDict):
    """One ``pipeline_health`` reading."""

    component: str
    check_name: str
    status: str
    value: float | None
    unit: str
    detail: dict[str, Any]
    observed_at: str


class CanaryLag(TypedDict):
    """End-to-end canary lag."""

    last_written_at: str | None
    last_stored_at: str | None
    store_lag_seconds: float | None
    screen_lag_seconds: float | None
    p95_screen_lag_seconds_30m: float | None
    target_seconds: float


class PipelineHealth(TypedDict):
    """Pipeline health."""

    generated_at: str
    status: str
    canary: CanaryLag
    checks: list[HealthCheck]
    validation_failures_24h: int
    collector_queue_size: float | None
    disk_free_bytes: float | None
    last_audit_seal_at: str | None


class StreamEvent(TypedDict):
    """The JSON ``data`` of one server-sent event."""

    id: str
    type: StreamType
    ingested_at: str
    data: Detection | RunSummary | SessionSummary | HealthCheck | CanaryLag


# --------------------------------------------------------------------------
# Graph model: one TypedDict per graph.schema.json definition
# --------------------------------------------------------------------------


class GraphScope(TypedDict):
    """What a graph describes."""

    run_key: str | None
    session_id: str | None


class GraphNode(TypedDict):
    """A node with a generated id and a plain-text label."""

    id: str
    label: str
    kind: str
    status: str
    declared: bool
    parent: str | None
    started: str | None
    ended: str | None
    duration_seconds: float | None
    retries: int | None


class GraphEdge(TypedDict):
    """An edge between two generated node ids."""

    id: str
    source: str
    target: str
    kind: str
    style: str
    label: str
    duration_seconds: float | None
    retries: int | None
    gate_wait_seconds: float | None
    link_method: LinkMethod | None


class GraphTableColumn(TypedDict):
    """One column of a graph's table twin."""

    key: str
    label: str


class GraphTable(TypedDict):
    """The table twin that carries the same facts as the graph."""

    caption: str
    columns: list[GraphTableColumn]
    rows: list[dict[str, JsonScalar]]


class GraphModel(TypedDict):
    """The model behind every Mermaid flowchart (contracts/graph.schema.json)."""

    schema_version: str
    graph_id: str
    kind: GraphKind
    title: str
    alt: str
    direction: str
    generated_at: str
    scope: GraphScope
    nodes: list[GraphNode]
    edges: list[GraphEdge]
    table: GraphTable


# --------------------------------------------------------------------------
# Protocols
# --------------------------------------------------------------------------


class Queries(Protocol):  # pylint: disable=too-many-public-methods  # one per endpoint
    """Read-only queries shared by the API and the UI (``crewdash.queries``).

    One method per read endpoint of ``api.openapi.yaml``; list methods take their
    filters as keyword-only arguments, mirroring the endpoints' query parameters.

    Every method runs parameterized SQL as the read-only database user
    (``Settings.store.reader_user``). Ledger counts use ``uniqExact(event_id)``
    or ``FINAL``; OTel totals deduplicate on ``(TraceId, SpanId)`` or the log
    record's ``event.sequence`` within its ``session.id`` before aggregating.
    Methods returning one record return ``None`` when it does not exist.
    """

    def overview(self) -> Overview:
        """Return what is running now and today's totals."""

    def stats(self, *, since: str | None = None, until: str | None = None) -> Stats:
        """Return cross-workflow statistics for a window (default: last 30 days)."""

    def workflows(self) -> list[WorkflowSummary]:
        """Return every workflow seen, newest run first."""

    def workflow(self, workflow_key: str) -> WorkflowDetail | None:
        """Return one workflow with its recent runs and trend."""

    def runs(  # pylint: disable=too-many-arguments  # contract: openapi filters
        self,
        *,
        project: str | None = None,
        workflow: str | None = None,
        status: str | None = None,
        since: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[RunSummary]:
        """Return runs, newest first."""

    def run(self, run_key: str) -> RunSummary | None:
        """Return one run."""

    def run_document(self, run_key: str) -> RunDocument | None:
        """Return the run.json-compatible document of a run."""

    def run_events(
        self, run_key: str, *, after: int | None = None, limit: int = 500
    ) -> list[LedgerEvent]:
        """Return a run's ledger lines in line order, after a line number."""

    def steps(self, run_key: str) -> list[StepRow]:
        """Return the declared and observed steps of a run, in order."""

    def step_timeline(self, run_key: str, step_id: str) -> StepTimeline | None:
        """Return a step's agent and tool timeline."""

    def efficiency(self, run_key: str) -> Efficiency | None:
        """Return a run's efficiency figures."""

    def run_sessions(self, run_key: str) -> list[SessionSummary]:
        """Return the sessions attributed to a run."""

    def sessions(  # pylint: disable=too-many-arguments  # contract: openapi filters
        self,
        *,
        state: str | None = None,
        run_key: str | None = None,
        attributed: bool | None = None,
        since: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[SessionSummary]:
        """Return sessions, most recently active first."""

    def session(self, session_id: str) -> SessionSummary | None:
        """Return one session."""

    def agent_links(self, session_id: str) -> list[AgentLink]:
        """Return the strongest lineage link of every sub-agent in a session."""

    def tool_calls(
        self, session_id: str, *, agent_id: str | None = None
    ) -> list[ToolCall]:
        """Return a session's tool calls in start order."""

    def detections(  # pylint: disable=too-many-arguments  # contract: openapi filters
        self,
        *,
        severity: str | None = None,
        status: str | None = None,
        analytic_uid: str | None = None,
        acknowledged: bool | None = None,
        run_key: str | None = None,
        session_id: str | None = None,
        since: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Detection]:
        """Return detections, newest first."""

    def detection(self, finding_uid: str) -> Detection | None:
        """Return one detection."""

    def detection_summary(  # pylint: disable=too-many-arguments
        self,
        *,
        status: str | None = None,
        analytic_uid: str | None = None,
        acknowledged: bool | None = None,
        run_key: str | None = None,
        session_id: str | None = None,
        since: str | None = None,
    ) -> DetectionSummary:
        """Return counts by severity and rule over every matching detection."""

    def catalog(self) -> list[CatalogRule]:
        """Return the loaded detection rules."""

    def pipeline_health(self) -> PipelineHealth:
        """Return pipeline health, including canary lag."""

    def stream_events(
        self,
        *,
        after: str | None = None,
        types: Sequence[StreamType] | None = None,
        limit: int = 200,
    ) -> list[StreamEvent]:
        """Return stream events after an ``ingested_at`` cursor, oldest first."""


class AckWriter(Protocol):  # pylint: disable=too-few-public-methods  # Protocol seam
    """The API's only write, also implemented by ``crewdash.queries``.

    It runs as ``Settings.store.ack_user``, which holds SELECT and INSERT on
    ``detections`` and nothing else. It inserts a new version of the finding's
    row with ``acknowledged = 1``; ``ReplacingMergeTree(ingested_at)`` keeps the
    newest version. The detect engine carries the acknowledgement forward when it
    updates a finding.
    """

    def acknowledge_detection(
        self, finding_uid: str, *, acknowledged_by: str = "operator"
    ) -> Detection | None:
        """Acknowledge a detection and return it, or None when it does not exist."""


class Graphs(Protocol):
    """Graph building and Mermaid rendering (``crewdash.graphs``).

    Builders return the ``graph.schema.json`` model with generated node ids and
    plain-text labels. ``render_mermaid`` passes every label through
    ``escape_label`` and never emits ``%%{init}%%``, ``click``, ``classDef``, or a
    style directive from data.
    """

    def declared_graph(self, run: RunSummary, steps: Sequence[StepRow]) -> GraphModel:
        """Return the declared graph: steps and sub-steps in declared order."""

    def observed_graph(self, run: RunSummary, steps: Sequence[StepRow]) -> GraphModel:
        """Return the observed graph; undeclared nodes are dashed."""

    def session_tree(
        self,
        session: SessionSummary,
        links: Sequence[AgentLink],
        tools: Sequence[ToolCall],
    ) -> GraphModel:
        """Return a session's agent tree with its tool calls."""

    def services_graph(self, health: PipelineHealth) -> GraphModel:
        """Return the Compose services graph with health."""

    def render_mermaid(self, graph: GraphModel) -> str:
        """Return the Mermaid flowchart source of a graph model."""

    def escape_label(self, text: str) -> str:
        """Return a label with every character outside the allow-list entity-coded."""
