"""DET-09 Telemetry or detector gap (Tier 1).

Three kinds of gap, each one finding per thing that is quiet:

* a session whose hooks went silent while its telemetry continued, or the
  reverse, for ``source_gap_seconds``: one finding per session and silent
  source that counts the silences (``api_request`` records alone, a long
  model turn, do not make the hooks silent);
* a session active in the last ``dark_session_seconds`` with neither hooks
  nor telemetry: it was started without ``crewdash claude`` and is known from
  its transcript only (low);
* a detector tier that has not written a run row in ``detector_schedule_
  multiplier`` times its schedule (info: the Health page shows the same),
  not while the ingest heartbeat paused too (the host was asleep).

Split out of ``crewdash.detect.tier1`` on 2026-10-17, when the rule stopped
writing a new medium row for every silence and tier pause (77% of all
findings) and gained the dark-session finding. A running ledger's silence is
DET-13's (``crewdash.detect.tier2``).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final

from crewdash.detect.model import Dataset, Finding, HookEvent, run_attribution
from crewdash.detect.params import number

API_REQUEST: Final[str] = "api_request"
"""The telemetry record of one model call."""


def _silences(
    quiet: list[datetime], busy: list[tuple[datetime, str]], gap: float
) -> list[tuple[datetime, datetime, str]]:
    """Return (silent since, busy event time, event id) where one source went quiet.

    A source counts as quiet only after it has produced at least one event, so
    a session that never had a source is not a gap.
    """
    out: list[tuple[datetime, datetime, str]] = []
    reported: set[datetime] = set()
    index = 0
    last: datetime | None = None
    for when, event_id in busy:
        while index < len(quiet) and quiet[index] <= when:
            last = quiet[index]
            index += 1
        if last is None or last in reported:
            continue
        if (when - last).total_seconds() > gap:
            reported.add(last)
            out.append((last, when, event_id))
    return out


def _silence_length(since: datetime, quiet: list[datetime], now: datetime) -> float:
    """Return how long the quiet source stayed silent after ``since``: until
    its next event, or until now when it has not spoken again."""
    end = next((when for when in quiet if when > since), now)
    return max((end - since).total_seconds(), 0.0)


def _source_gap_findings(
    ds: Dataset, session_id: str, hooks: list[HookEvent], gap: float
) -> list[Finding]:
    """One finding per (session, silent source): every silence counted, the
    longest named, the newest ones as evidence."""
    records = ds.logs_by_session().get(session_id, [])
    if not hooks or not records:
        return []
    scope = run_attribution(ds, session_id)
    hook_times = [(e.ts, e.event_id) for e in hooks]
    log_times = [(r.ts, r.event_id) for r in records]
    hook_busy = [(r.ts, r.event_id) for r in records if r.event_name != API_REQUEST]
    findings: list[Finding] = []
    for quiet_name, quiet, busy in (
        ("otel", [t for t, _ in log_times], hook_times),
        ("hooks", [t for t, _ in hook_times], hook_busy),
    ):
        silences = _silences(quiet, busy, gap)
        if not silences:
            continue
        longest = max(_silence_length(since, quiet, ds.now) for since, _, _ in silences)
        findings.append(
            Finding(
                rule_id="DET-09",
                key=f"{session_id}:{quiet_name}",
                message=(
                    f"{quiet_name} silent {len(silences)} time(s) while the other "
                    f"source continued, {int(longest)} s at the longest"
                ),
                severity="medium",
                first_seen=silences[0][0],
                last_seen=silences[-1][1],
                count=len(silences),
                session_id=session_id,
                event_ids=[event_id for _, _, event_id in silences[-10:]],
                tables=["hook_events", "otel_logs"],
                params={
                    "silent_source": quiet_name,
                    "longest_silence_seconds": int(longest),
                },
                scope=scope,
            )
        )
    return findings


def _dark_session_findings(ds: Dataset, recent: float) -> list[Finding]:
    """Sessions active lately that sent neither hook events nor telemetry."""
    hooks = ds.hooks_by_session()
    logs = ds.logs_by_session()
    findings: list[Finding] = []
    for session in ds.sessions:
        last = session.last_event_at
        if last is None or (ds.now - last).total_seconds() > recent:
            continue
        if session.session_id in hooks or session.session_id in logs:
            continue
        findings.append(
            Finding(
                rule_id="DET-09",
                key=f"{session.session_id}:dark",
                message=(
                    "session active with no hook events and no telemetry: it was "
                    "started without crewdash claude, so tool calls and cost are "
                    "not recorded"
                ),
                severity="low",
                first_seen=session.started_at or last,
                last_seen=last,
                session_id=session.session_id,
                tables=["sessions"],
                params={"sources": "transcript"},
                scope=dict(
                    run_attribution(ds, session.session_id),
                    session_id=session.session_id,
                ),
            )
        )
    return findings


def _stale_tier_findings(
    ds: Dataset, expected: Mapping[str, float], multiplier: float
) -> list[Finding]:
    """A detector tier that has not written a run row in twice its schedule.

    One finding per tier (``info``), and none while the ingest heartbeat has
    paused too, because then the whole host was asleep and every tier resumes
    together.
    """
    latest: dict[str, datetime] = {}
    ingest_last: datetime | None = None
    for reading in ds.health:
        if reading.component in expected and reading.check_name == "run":
            latest[reading.component] = max(
                reading.observed_at, latest.get(reading.component, reading.observed_at)
            )
        heartbeat = reading.check_name == "heartbeat"
        if reading.component.startswith("ingest.") and heartbeat:
            ingest_last = max(reading.observed_at, ingest_last or reading.observed_at)
    tier1 = expected.get("detect.tier1", 60.0)
    if ingest_last is not None:
        if (ds.now - ingest_last).total_seconds() > multiplier * tier1:
            return []
    findings: list[Finding] = []
    for component, last in sorted(latest.items()):
        stale = (ds.now - last).total_seconds()
        if stale > multiplier * expected[component]:
            findings.append(
                Finding(
                    rule_id="DET-09",
                    key=f"{component}:stale",
                    message=f"{component} has not written a run row for {int(stale)} s",
                    severity="info",
                    first_seen=last,
                    last_seen=ds.now,
                    tables=["pipeline_health"],
                    params={"component": component, "stale_seconds": int(stale)},
                )
            )
    return findings


def det09_telemetry_gap(ds: Dataset, params: Mapping[str, Any]) -> list[Finding]:
    """Source silence while the other source continues; dark sessions; stale tiers."""
    gap = number(params, "source_gap_seconds", 300.0)
    recent = number(params, "dark_session_seconds", 3600.0)
    multiplier = number(params, "detector_schedule_multiplier", 2.0)
    expected = {
        "detect.tier1": number(params, "tier1_heartbeat_seconds", 60.0),
        "detect.tier2": number(params, "tier2_heartbeat_seconds", 300.0),
        "detect.tier3": number(params, "tier3_heartbeat_seconds", 60.0),
    }
    findings: list[Finding] = []
    for session_id, hooks in sorted(ds.hooks_by_session().items()):
        findings.extend(_source_gap_findings(ds, session_id, hooks, gap))
    findings.extend(_dark_session_findings(ds, recent))
    findings.extend(_stale_tier_findings(ds, expected, multiplier))
    return findings
