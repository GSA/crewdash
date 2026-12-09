"""Trace lineage from the collector's OTLP file spool (``spool/otlp``).

The collector stores OTLP data itself (its ClickHouse exporter); ingest reads
the spooled OTLP JSON lines only for the ``trace`` lineage step and stores no
span. A sub-agent span carries ``agent_id``; its parent is the span's
``parent_agent_id`` attribute when present, otherwise the ``agent_id`` of the
``Agent``/``Task`` tool span it nests under (``''`` for the main agent), whose
``tool_use_id`` is the spawn. Every sub-agent span also gives its sub-agent a
lineage row (``ambiguous`` until a source answers).

That the file exporter writes one OTLP JSON
export per line into ``spool/otlp`` is a configuration of the collector
(unverified here); the fixtures use that shape.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from crewdash.config import IngestSettings
from crewdash.ingest.common import SourceCounters
from crewdash.ingest.ids import SOURCE_OTEL, SUBAGENT_TOOLS
from crewdash.ingest.lineage import LineageResolver, Link, lineage_batch
from crewdash.ingest.sink import Batch, Row
from crewdash.ingest.streams import SpoolFiles, TailedFile, poll_due
from crewdash.ingest.watermark import Watermarks

LOG = logging.getLogger(__name__)

KIND: Final[str] = "otlp"
MAX_LINES_PER_POLL: Final[int] = 500
OTLP_LINE_FACTOR: Final[int] = 64
"""OTLP export lines hold whole batches: the line limit is 64x the record limit."""
INDEX_CAP: Final[int] = 200_000
"""Tool spans and waiting sub-agent spans kept in memory before the oldest go."""


def attributes(items: object) -> dict[str, str]:
    """Flatten OTLP JSON ``attributes`` to strings (string, int, double, bool)."""
    flat: dict[str, str] = {}
    if not isinstance(items, list):
        return flat
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("key"), str):
            continue
        value = item.get("value")
        if not isinstance(value, dict):
            continue
        for kind in ("stringValue", "intValue", "doubleValue", "boolValue"):
            if kind in value and value[kind] is not None:
                raw = value[kind]
                flat[item["key"]] = (
                    str(raw).lower() if isinstance(raw, bool) else str(raw)
                )
                break
    return flat


@dataclass(frozen=True)
class SpanTool:
    """The tool call a span records (both fields empty when it records none)."""

    name: str
    use_id: str


@dataclass(frozen=True)
class SpanInfo:
    """The lineage-relevant facts of one span."""

    trace_id: str
    span_id: str
    parent_span_id: str
    session_id: str
    agent_id: str
    parent_agent_id: str | None
    tool: SpanTool

    @property
    def tool_name(self) -> str:
        """The span's ``tool_name`` attribute ('' when absent)."""
        return self.tool.name

    @property
    def tool_use_id(self) -> str:
        """The span's tool call id ('' when absent)."""
        return self.tool.use_id

    @property
    def ref(self) -> str:
        """Evidence pointer into ``otel_traces``."""
        return f"span:{self.trace_id}/{self.span_id}"


def iter_spans(export: Mapping[str, Any]) -> Iterator[SpanInfo]:
    """Yield the spans of one OTLP JSON traces export."""
    resource_spans = export.get("resourceSpans")
    if not isinstance(resource_spans, list):
        return
    for resource_span in resource_spans:
        if not isinstance(resource_span, dict):
            continue
        resource = resource_span.get("resource")
        resource_attrs = attributes(
            resource.get("attributes") if isinstance(resource, dict) else None
        )
        scope_spans = resource_span.get("scopeSpans")
        for scope_span in scope_spans if isinstance(scope_spans, list) else []:
            spans = scope_span.get("spans") if isinstance(scope_span, dict) else None
            for span in spans if isinstance(spans, list) else []:
                if isinstance(span, dict):
                    info = _span_info(span, resource_attrs)
                    if info is not None:
                        yield info


def _span_info(
    span: Mapping[str, Any], resource_attrs: Mapping[str, str]
) -> SpanInfo | None:
    """Return the lineage facts of one span, or None without ids."""
    trace_id = span.get("traceId")
    span_id = span.get("spanId")
    if not isinstance(trace_id, str) or not isinstance(span_id, str):
        return None
    attrs = attributes(span.get("attributes"))
    parent = span.get("parentSpanId")
    return SpanInfo(
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent if isinstance(parent, str) else "",
        session_id=attrs.get("session.id") or resource_attrs.get("session.id", ""),
        agent_id=attrs.get("agent_id", ""),
        parent_agent_id=attrs.get("parent_agent_id"),
        tool=SpanTool(
            name=attrs.get("tool_name", ""),
            use_id=attrs.get("tool_use_id") or attrs.get("gen_ai.tool.call.id", ""),
        ),
    )


@dataclass
class TraceIndex:
    """Tool spans seen so far, and sub-agent spans waiting for their tool span."""

    tool_spans: dict[tuple[str, str], SpanInfo] = field(default_factory=dict)
    waiting: dict[tuple[str, str], list[SpanInfo]] = field(default_factory=dict)


def link_span(index: TraceIndex, span: SpanInfo) -> list[tuple[str, str, Link]]:
    """Index a span; return ``(session, agent, link)`` for every new match.

    A sub-agent span is matched to the ``Agent``/``Task`` tool span it nests
    under; one that arrives before its tool span waits in the index for it.
    """
    found: list[tuple[str, str, Link]] = []
    if span.tool_name in SUBAGENT_TOOLS:
        key = (span.trace_id, span.span_id)
        index.tool_spans[key] = span
        _cap(index.tool_spans)
        for child in index.waiting.pop(key, []):
            found.extend(_trace_link(child, span))
    if span.agent_id and span.session_id:
        parent = index.tool_spans.get((span.trace_id, span.parent_span_id))
        if parent is not None:
            found.extend(_trace_link(span, parent))
        elif span.parent_agent_id is not None:
            found.extend(_trace_link(span, None))
        elif span.parent_span_id:
            key = (span.trace_id, span.parent_span_id)
            index.waiting.setdefault(key, []).append(span)
            _cap(index.waiting)
    return found


def _trace_link(child: SpanInfo, tool: SpanInfo | None) -> list[tuple[str, str, Link]]:
    """Return the trace link of a sub-agent span under ``tool`` (may be None)."""
    if tool is not None and tool.agent_id == child.agent_id:
        return []
    if child.parent_agent_id is not None:
        parent = child.parent_agent_id
    elif tool is not None:
        parent = tool.agent_id
    else:
        return []
    evidence = (tool.ref, child.ref) if tool is not None else (child.ref,)
    link = Link(
        "trace",
        parent=parent,
        spawn=tool.tool_use_id if tool is not None else "",
        evidence=evidence,
    )
    return [(child.session_id, child.agent_id, link)]


def _cap(index: dict[Any, Any]) -> None:
    """Drop the oldest entries of an index above ``INDEX_CAP``."""
    while len(index) > INDEX_CAP:
        del index[next(iter(index))]


class OtlpTraceSource:
    """Tail ``spool/otlp`` for trace spans and offer trace lineage links."""

    def __init__(
        self,
        spool_dir: Path,
        settings: IngestSettings,
        watermarks: Watermarks,
        lineage: LineageResolver,
    ) -> None:
        """Follow ``spool_dir``."""
        self._spool = SpoolFiles(KIND, spool_dir, watermarks)
        self._settings = settings
        self._lineage = lineage
        self._index = TraceIndex()
        self.counters = SourceCounters()

    @property
    def name(self) -> str:
        """The source's short name (``otlp``; it sends no heartbeat)."""
        return "otlp"

    def poll(self, has_capacity: Callable[[], bool] = lambda: True) -> list[Batch]:
        """Read new OTLP lines; return lineage updates with the watermark commit."""
        return poll_due(self._spool.refresh(), has_capacity, self._read, self._failed)

    def _failed(self, tailed: TailedFile, exc: OSError) -> None:
        """Count and log a spool file that cannot be read."""
        self.counters.count_error(exc)
        LOG.error("cannot read OTLP spool %s: %s", tailed.path, exc)

    def _read(self, name: str, tailed: TailedFile) -> list[Batch]:
        """Read one OTLP spool file (no batch when nothing is new)."""
        result = tailed.read(
            source=SOURCE_OTEL,
            max_line_bytes=self._settings.max_record_bytes * OTLP_LINE_FACTOR,
            max_lines=MAX_LINES_PER_POLL,
        )
        if result is None:
            self._spool.forget(name)
            return []
        if not result.lines:
            return []
        links: list[Row] = []
        for line in result.lines:
            if line.data is None:
                self.counters.oversized += 1
                continue
            try:
                export = json.loads(line.data.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self.counters.rejected += 1
                continue
            if not isinstance(export, dict):
                self.counters.rejected += 1
                continue
            self.counters.rows += 1
            for span in iter_spans(export):
                for session_id, agent_id, link in link_span(self._index, span):
                    links.extend(self._lineage.offer_link(session_id, agent_id, link))
                links.extend(
                    self._lineage.ensure_agent(
                        span.session_id, span.agent_id, (span.ref,)
                    )
                )
        batch = lineage_batch(links)
        batch.on_commit = tailed.commit_callback()
        return [batch]
