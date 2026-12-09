"""The tier runner behind ``crewdash-svc detect``.

* Tier 1 runs when an ingest batch lands (a source table's newest
  ``ingested_at`` moves), over a short window of recent data;
* Tier 2 runs every rule's ``every_seconds`` (300; DET-23 weekly) over the
  baseline window;
* Tier 3 runs when a step, sub-agent, or session closes (a new ``step_end``,
  ``SubagentStop``, or ``SessionEnd`` since the last run);
* Tier 4 is not built (DET-19 stays a catalog row).

Every tier run writes a ``pipeline_health`` row (component ``detect.tierN``,
check ``run``), which DET-09 watches. Findings become ``detections`` rows
through the alert budget; a finding already written is rewritten only when
its count, last-seen time, or severity changes, keeping its acknowledgement
and its push decision (a severity raise is routed again).
"""

from __future__ import annotations

import copy
import json
import logging
import time
from abc import abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Protocol

from crewdash.detect.budget import AlertBudget
from crewdash.detect.model import Dataset, Finding, iso
from crewdash.detect.rows import ACTIVITY_CREATE, ACTIVITY_UPDATE, detection_row
from crewdash.detect.rules import SEVERITY_ORDER, Rule, params_for_evidence, runnable

LOG = logging.getLogger("crewdash.detect")

TIER1_WINDOW: Final[timedelta] = timedelta(hours=6)
TIER2_WINDOW: Final[timedelta] = timedelta(days=36)
TIER3_WINDOW: Final[timedelta] = timedelta(days=30)
HEARTBEAT_SECONDS: Final[float] = 60.0
DEFAULT_POLL_SECONDS: Final[float] = 2.0
OTEL_MARK: Final[str] = "otel_logs"
"""The watermark of the telemetry table (``DetectStore.watermarks``)."""
OTEL_DEBOUNCE_SECONDS: Final[float] = 30.0
"""Tier 1 runs for new telemetry at most this often (2026-10-17: it ran every
7 s on a live session, each run reloading six hours of data)."""


@dataclass(frozen=True)
class Acknowledgement:
    """A finding's acknowledgement columns, carried over when it is rewritten."""

    acknowledged: int = 0
    acknowledged_at: str | None = None
    acknowledged_by: str = ""


@dataclass(frozen=True)
class Known:
    """What the engine remembers of a finding it has written."""

    count: int
    last_seen: str
    severity: str
    push_decision: str
    first_seen: str
    ack: Acknowledgement = field(default_factory=Acknowledgement)


class DetectStore(Protocol):
    """The store operations the engine needs (``crewdash.detect.store``)."""

    # Abstract members: implementations return the annotated types; the
    # decorator tells type and lint checkers these bodies are declarations.

    @abstractmethod
    def load(self, since: datetime, until: datetime) -> Dataset:
        """Return the dataset of the window [since, until]."""

    @abstractmethod
    def watermarks(self) -> dict[str, str]:
        """Return the newest ingested_at (or close-event marker) per source."""

    @abstractmethod
    def known_findings(self, since: datetime) -> dict[str, Known]:
        """Return the stored findings written since ``since`` by finding_uid."""

    @abstractmethod
    def acknowledgements(
        self, finding_uids: Sequence[str]
    ) -> dict[str, Acknowledgement]:
        """Return the newest stored acknowledgement of each listed finding."""

    @abstractmethod
    def pushed_rows(self, since: datetime) -> list[dict[str, Any]]:
        """Return (time, push_decision, severity, analytic_uid) rows since then."""

    @abstractmethod
    def insert_detections(self, rows: Sequence[Mapping[str, Any]]) -> None:
        """Insert detection rows."""

    @abstractmethod
    def insert_catalog(self, rows: Sequence[Mapping[str, Any]]) -> None:
        """Insert detections_catalog rows."""

    @abstractmethod
    def insert_health(self, rows: Sequence[Mapping[str, Any]]) -> None:
        """Insert pipeline_health rows."""


def evaluate(
    ds: Dataset, rules: Sequence[Rule], errors: list[str] | None = None
) -> list[tuple[Rule, Finding]]:
    """Run each rule's detector over ``ds`` and return (rule, finding) pairs.

    A detector that raises is logged and skipped (its id is appended to
    ``errors``), so one broken rule cannot stop the others.
    """
    out: list[tuple[Rule, Finding]] = []
    for rule in rules:
        if not rule.runnable:
            continue
        try:
            found = rule.detector()(ds, rule.params)
        except Exception:  # pylint: disable=broad-exception-caught
            LOG.exception("detector %s failed", rule.rule_id)
            if errors is not None:
                errors.append(rule.rule_id)
            continue
        base = params_for_evidence(rule.params)
        for finding in found:
            finding.params = {**base, **finding.params}
            out.append((rule, finding))
    return out


@dataclass
class RowWriter:
    """Turn findings into new or updated detections rows through the budget."""

    budget: AlertBudget
    known: dict[str, Known] = field(default_factory=dict)

    def rows(
        self, pairs: Sequence[tuple[Rule, Finding]], now: datetime
    ) -> list[dict[str, Any]]:
        """Return the rows to insert for ``pairs`` and remember them."""
        out: list[dict[str, Any]] = []
        for rule, finding in pairs:
            uid = finding.finding_uid
            previous = self.known.get(uid)
            if previous is None:
                decision = self.budget.decide(
                    finding.severity, now, rule.rule_id, rule.max_per_day
                )
                row = detection_row(
                    finding,
                    title=rule.title,
                    tier=rule.tier,
                    push_decision=decision,
                    now=now,
                    activity_id=ACTIVITY_CREATE,
                )
            else:
                raised = SEVERITY_ORDER.get(finding.severity, 0) > SEVERITY_ORDER.get(
                    previous.severity, 0
                )
                if (
                    not raised
                    and previous.count == finding.count
                    and previous.last_seen == iso(finding.last_seen)
                ):
                    continue
                decision = previous.push_decision
                if raised:
                    decision = self.budget.decide(
                        finding.severity, now, rule.rule_id, rule.max_per_day
                    )
                first = _parse(previous.first_seen) or finding.first_seen
                row = detection_row(
                    finding,
                    title=rule.title,
                    tier=rule.tier,
                    push_decision=decision,
                    now=now,
                    activity_id=ACTIVITY_UPDATE,
                    acknowledged=previous.ack.acknowledged,
                    acknowledged_at=previous.ack.acknowledged_at,
                    acknowledged_by=previous.ack.acknowledged_by,
                    first_seen=first,
                )
            self.known[uid] = Known(
                count=row["count"],
                last_seen=row["last_seen_time"],
                severity=finding.severity,
                push_decision=row["push_decision"],
                first_seen=row["first_seen_time"],
                ack=Acknowledgement(
                    acknowledged=row["acknowledged"],
                    acknowledged_at=row["acknowledged_at"],
                    acknowledged_by=row["acknowledged_by"],
                ),
            )
            out.append(row)
        return out


def _parse(stamp: str) -> datetime | None:
    """Parse a stored stamp back into a datetime."""
    from crewdash.detect.model import (  # pylint: disable=import-outside-toplevel
        parse_ts,
    )

    return parse_ts(stamp)


@dataclass(frozen=True)
class TierOutcome:
    """What one tier run produced: rows written, rules that failed, seconds."""

    findings: int = 0
    failed: tuple[str, ...] = ()
    seconds: float = 0.0


def health_row(
    tier: int,
    now: datetime,
    outcome: TierOutcome,
    budget: AlertBudget | None = None,
) -> dict[str, Any]:
    """Return the pipeline_health row of one tier run (DET-09 watches it).

    With ``budget`` the detail carries today's push counters, so the alert
    budget can be read off the Health page.
    """
    detail: dict[str, Any] = {
        "failed_rules": list(outcome.failed),
        "seconds": round(outcome.seconds, 3),
    }
    if budget is not None:
        day = now.date()
        detail["pushed_today"] = budget.pushed[day]
        detail["medium_pushed_today"] = budget.medium_pushed[day]
        detail["push_cap"] = budget.max_pushed_per_day
    return {
        "component": f"detect.tier{tier}",
        "check_name": "run",
        "status": "warn" if outcome.failed else "ok",
        "value": float(outcome.findings),
        "unit": "count",
        "detail": json.dumps(detail, separators=(",", ":")),
        "observed_at": iso(now),
        "ingested_at": iso(now),
    }


@dataclass
class Engine:  # pylint: disable=too-many-instance-attributes
    """Schedule the tiers against a store and write what they find."""

    store: DetectStore
    rules: Sequence[Rule]
    writer: RowWriter
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    marks: dict[str, str] = field(default_factory=dict)
    last_tier2: dict[str, datetime] = field(default_factory=dict)
    last_heartbeat: dict[int, datetime] = field(default_factory=dict)

    def start(self) -> None:
        """Write the catalog and restore findings and today's budget."""
        now = self.clock()
        self.store.insert_catalog([rule.catalog_row(now) for rule in self.rules])
        self.writer.known.update(self.store.known_findings(now - TIER2_WINDOW))
        self.writer.budget.restore(self.store.pushed_rows(now - timedelta(days=1)))
        self.marks = self.store.watermarks()

    def run_tier(self, tier: int, rules: Sequence[Rule] | None = None) -> int:
        """Run one tier now and return the number of rows written."""
        now = self.clock()
        window = {1: TIER1_WINDOW, 2: TIER2_WINDOW, 3: TIER3_WINDOW}[tier]
        started = time.monotonic()
        ds = self.store.load(now - window, now)
        failed: list[str] = []
        pairs = evaluate(
            ds, rules if rules is not None else runnable(self.rules, tier), failed
        )
        self._carry_acknowledgements(pairs)
        saved_known = dict(self.writer.known)
        saved_budget = copy.deepcopy(self.writer.budget)
        rows = self.writer.rows(pairs, now)
        if rows:
            try:
                self.store.insert_detections(rows)
            except Exception:
                # A store outage must not mark findings as written or spend budget.
                self.writer.known = saved_known
                self.writer.budget = saved_budget
                raise
        outcome = TierOutcome(len(rows), tuple(failed), time.monotonic() - started)
        self.store.insert_health([health_row(tier, now, outcome, self.writer.budget)])
        self.last_heartbeat[tier] = now
        return len(rows)

    def _carry_acknowledgements(self, pairs: Sequence[tuple[Rule, Finding]]) -> None:
        """Take the store's newest acknowledgement of each finding about to be
        rewritten, so an operator's acknowledgement written since the engine
        last saw the finding survives the rewrite."""
        table = self.writer.known
        uids = sorted({f.finding_uid for _, f in pairs if f.finding_uid in table})
        if not uids:
            return
        for uid, ack in self.store.acknowledgements(uids).items():
            known = table.get(uid)
            if known is not None and ack.acknowledged and not known.ack.acknowledged:
                table[uid] = replace(known, ack=ack)

    def heartbeat(self, tier: int) -> None:
        """Write a tier's health row without a run (nothing to evaluate)."""
        now = self.clock()
        self.store.insert_health([health_row(tier, now, TierOutcome())])
        self.last_heartbeat[tier] = now

    def tick(self) -> dict[int, int]:
        """Run whatever is due and return rows written per tier."""
        now = self.clock()
        written: dict[int, int] = {}
        marks = self.store.watermarks()
        moved = {k for k in marks if marks.get(k, "") != self.marks.get(k, "")}
        self.marks = marks
        closed = any(k.startswith("close:") for k in moved)
        batch = any(not k.startswith("close:") and k != OTEL_MARK for k in moved)
        since_tier1 = (
            now - self.last_heartbeat.get(1, datetime.min.replace(tzinfo=UTC))
        ).total_seconds()
        due_hb = {
            tier: (
                now - self.last_heartbeat.get(tier, datetime.min.replace(tzinfo=UTC))
            ).total_seconds()
            >= HEARTBEAT_SECONDS
            for tier in (1, 3)
        }
        # Telemetry lands every few seconds while a session runs; it is a
        # batch for Tier 1 at most every OTEL_DEBOUNCE_SECONDS.
        otel_batch = OTEL_MARK in moved and since_tier1 >= OTEL_DEBOUNCE_SECONDS
        if batch or otel_batch or due_hb[1]:
            written[1] = self.run_tier(1)
        tier2_due = [
            rule
            for rule in runnable(self.rules, 2)
            if rule.rule_id not in self.last_tier2
            or (now - self.last_tier2[rule.rule_id]).total_seconds()
            >= (rule.every_seconds or 300)
        ]
        if tier2_due:
            written[2] = self.run_tier(2, tier2_due)
            for rule in tier2_due:
                self.last_tier2[rule.rule_id] = now
        # Tier 3 reads 30 days: it runs on a close event and once at start;
        # a heartbeat with nothing closed writes its health row only.
        if closed or 3 not in self.last_heartbeat:
            written[3] = self.run_tier(3)
        elif due_hb[3]:
            self.heartbeat(3)
        return written

    def run_forever(
        self,
        poll_seconds: float = DEFAULT_POLL_SECONDS,
        should_stop: Callable[[], bool] = lambda: False,
    ) -> None:
        """Tick until ``should_stop`` returns True; a store outage is retried."""
        backoff = poll_seconds
        started = False
        while not should_stop():
            try:
                if not started:
                    self.start()
                    started = True
                self.tick()
                backoff = poll_seconds
            except Exception:  # pylint: disable=broad-exception-caught
                LOG.exception("detect tick failed; retrying in %.0f s", backoff)
                backoff = min(backoff * 2, 60.0)
            time.sleep(backoff)
