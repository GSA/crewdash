"""Anomalies page: detections as a worklist, with evidence and acknowledgement.

The status, rule, and acknowledged filters sit above a live view re-queried
every two seconds: the counts every time, the rows only when the
counts or the newest ``last_seen`` moved. The view starts with severity chips
that carry the count of each severity (``st.segmented_control``), then one
table of the findings; selecting a row shows that finding's card below: its
severity as a glyph and a word, its rule, links to its evidence page
(``/anomalies?finding=<finding_uid>``), its run, and its session, and an
Acknowledge button. "Acknowledge all shown" acknowledges every open finding
in the table after a confirmation. Acknowledging goes through the
``AckWriter`` Protocol; without one the buttons are disabled and say why.
``?run=`` and ``?session=`` scope the list to one run or session.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Final

import streamlit as st

from crewdash.ui.backend import Backend
from crewdash.ui.nav import link, param
from crewdash.ui.text import (
    DASH,
    MAX_PROSE_CHARS,
    SEVERITIES,
    fmt_group,
    fmt_time,
    md_escape,
    severity_key,
    short_id,
    status_label,
)
from crewdash.ui.widgets import (
    LIVE_SECONDS,
    QueryFailed,
    column_config,
    fetch,
    heading,
    require_backend,
    safe,
    status_badge,
    table,
    table_data,
)

if TYPE_CHECKING:
    from contracts.interfaces import Detection, DetectionSummary

LOG = logging.getLogger(__name__)
ALL: Final[str] = "All"
STATUSES: Final[tuple[str, ...]] = ("New", "In Progress", "Suppressed", "Resolved")
"""OCSF status captions (unverified, as in contracts/fields.csv)."""
ACK_CHOICES: Final[tuple[str, ...]] = (ALL, "Unacknowledged", "Acknowledged")
KEY_SEVERITY: Final[str] = "anomalies_severity"
KEY_STATUS: Final[str] = "anomalies_status"
KEY_RULE: Final[str] = "anomalies_rule"
KEY_ACK: Final[str] = "anomalies_ack"
KEY_MESSAGE: Final[str] = "anomalies_message"
KEY_TABLE: Final[str] = "anomalies_table"
KEY_ACK_ALL: Final[str] = "ack-all"
KEY_PROBE: Final[str] = "anomalies_probe"
KEY_ROWS: Final[str] = "anomalies_rows"
ACKNOWLEDGED_BY: Final[str] = "operator"
NO_WRITER: Final[str] = "Acknowledging needs the acknowledgement writer."
SELECT_HINT: Final[str] = (
    "Select a row to see the finding's evidence and acknowledge it."
)
MAX_ROWS: Final[int] = 200
FULL_ROWS: Final[int] = 12
"""A findings table with more rows than this scrolls at ``TABLE_HEIGHT``."""
TABLE_HEIGHT: Final[int] = 420
"""Pixel height of the findings table: it scrolls instead of growing."""


def render() -> None:
    """Draw the Anomalies page."""
    st.title("Anomalies")
    backend = require_backend()
    finding = param("finding")
    run_key = param("run")
    session_id = param("session")
    if finding is not None:
        _detail(backend, finding)
    _filters(backend)
    live_detections(backend, run_key, session_id)


def _filters(backend: Backend) -> None:
    """The filter row: status, rule, acknowledged state (severity is live)."""
    rules = safe("The detection rules", backend.queries.catalog) or []
    rule_titles = {rule["analytic_uid"]: rule["title"] for rule in rules}
    with st.container(border=True):
        columns = st.columns(3)
        columns[0].selectbox("Status", (ALL, *STATUSES), key=KEY_STATUS)
        columns[1].selectbox(
            "Detection",
            (ALL, *sorted(rule_titles)),
            key=KEY_RULE,
            format_func=lambda uid: (
                uid if uid == ALL else f"{uid} · {rule_titles.get(uid, '')}"
            ),
        )
        columns[2].selectbox("Acknowledged", ACK_CHOICES, key=KEY_ACK)


def filter_values() -> dict[str, object]:
    """Return the filter row's choices as ``Queries.detections`` keywords."""
    severity = st.session_state.get(KEY_SEVERITY, ALL)
    status = st.session_state.get(KEY_STATUS, ALL)
    rule = st.session_state.get(KEY_RULE, ALL)
    ack = st.session_state.get(KEY_ACK, ALL)
    acknowledged = None if ack == ALL else ack == "Acknowledged"
    return {
        "severity": None if severity in (ALL, None) else severity,
        "status": None if status == ALL else status,
        "analytic_uid": None if rule == ALL else rule,
        "acknowledged": acknowledged,
    }


def acknowledge(backend: Backend, finding_uid: str) -> None:
    """Button callback: acknowledge a detection and remember the outcome."""
    if backend.acks is None:
        st.session_state[KEY_MESSAGE] = ("error", NO_WRITER)
        return
    try:
        result = backend.acks.acknowledge_detection(
            finding_uid, acknowledged_by=ACKNOWLEDGED_BY
        )
    except Exception as exc:  # pylint: disable=broad-exception-caught
        LOG.exception("acknowledge failed")
        st.session_state[KEY_MESSAGE] = (
            "error",
            f"The acknowledgement failed ({type(exc).__name__}).",
        )
        return
    if result is None:
        st.session_state[KEY_MESSAGE] = ("warning", "That detection no longer exists.")
    else:
        st.session_state[KEY_MESSAGE] = (
            "success",
            f"Acknowledged {md_escape(result['analytic_uid'])}: "
            f"{md_escape(result['finding_title'])}.",
        )


def acknowledge_all(backend: Backend, finding_uids: Sequence[str]) -> None:
    """Button callback: acknowledge every listed finding; report the tally."""
    if backend.acks is None:
        st.session_state[KEY_MESSAGE] = ("error", NO_WRITER)
        return
    done = failed = 0
    for finding_uid in finding_uids:
        try:
            result = backend.acks.acknowledge_detection(
                finding_uid, acknowledged_by=ACKNOWLEDGED_BY
            )
        except Exception:  # pylint: disable=broad-exception-caught
            LOG.exception("acknowledge failed: %s", finding_uid)
            failed += 1
            continue
        done += 1 if result is not None else 0
    text = f"Acknowledged {fmt_group(done)} findings."
    if failed:
        text += f" {fmt_group(failed)} acknowledgements failed."
    st.session_state[KEY_MESSAGE] = ("error" if failed else "success", text)


def severity_of(item: Detection) -> str:
    """Return a detection's severity word (``high``, ``medium``, ``low``, ``info``).

    The store keeps OCSF captions (``High``, ``Informational``) and ids; the
    counts, the filter words, and the labels all use the one severity word.
    """
    return severity_key(item["severity_id"], item["severity"])


def _chip_label(choice: str, counts: dict[str, int], total: int) -> str:
    """Return a severity chip's text: its glyph, word, and count."""
    if choice == ALL:
        return f"{ALL} {fmt_group(total)}"
    return f"{status_label(choice)} {fmt_group(counts.get(choice, 0))}"


def _query(
    backend: Backend, filters: dict[str, object], **scope: str | None
) -> list[Detection]:
    """Run the detections query with the filters and the page scope."""
    found = backend.queries.detections(
        severity=_opt(filters["severity"]),
        status=_opt(filters["status"]),
        analytic_uid=_opt(filters["analytic_uid"]),
        acknowledged=_flag(filters["acknowledged"]),
        run_key=scope.get("run_key"),
        session_id=scope.get("session_id"),
        limit=MAX_ROWS,
    )
    return list(found)


def _rows_behind(
    backend: Backend,
    summary: DetectionSummary,
    filters: dict[str, object],
    scope: dict[str, str | None],
) -> list[Detection] | None:
    """Return the table's rows, re-queried only when something behind them moved.

    The summary (counts, open counts, and the newest ``last_seen``) is the
    probe: while it and the filters read as before, the rows fetched last time
    are the rows, so a quiet page costs one small count query every two
    seconds instead of two hundred full rows.
    """
    probe = repr((summary, filters, scope))
    if st.session_state.get(KEY_PROBE) == probe and KEY_ROWS in st.session_state:
        return list(st.session_state[KEY_ROWS])
    detections = safe("The detections", lambda: _query(backend, filters, **scope))
    if detections is not None:
        st.session_state[KEY_PROBE] = probe
        st.session_state[KEY_ROWS] = detections
    return detections


@st.fragment(run_every=LIVE_SECONDS)
def live_detections(
    backend: Backend, run_key: str | None, session_id: str | None
) -> None:
    """The live view: severity chips with counts, the table, the selected card."""
    _show_message()
    filters = filter_values()
    scope = {"run_key": run_key, "session_id": session_id}
    summary = safe(
        "The detection counts",
        lambda: backend.queries.detection_summary(
            status=_opt(filters["status"]),
            analytic_uid=_opt(filters["analytic_uid"]),
            acknowledged=_flag(filters["acknowledged"]),
            run_key=run_key,
            session_id=session_id,
        ),
    )
    if summary is None:
        return
    counts = {item["severity"]: item["count"] for item in summary["severities"]}
    chosen = st.segmented_control(
        "Severity",
        [ALL, *SEVERITIES],
        default=ALL,
        key=KEY_SEVERITY,
        format_func=lambda choice: _chip_label(choice, counts, summary["total"]),
    )
    severity = None if chosen in (ALL, None) else chosen
    detections = _rows_behind(
        backend, summary, {**filters, "severity": severity}, scope
    )
    if detections is None:
        return
    matching = summary["total"] if severity is None else counts.get(severity, 0)
    parts = []
    if run_key:
        parts.append("one run")
    if session_id:
        parts.append("one session")
    shown = fmt_group(len(detections))
    if len(detections) < matching:
        shown = f"{shown} newest of {fmt_group(matching)}"
    st.caption(
        f"{shown} detections"
        + (f", scoped to {' and '.join(parts)}" if parts else "")
        + f"; refreshes every {LIVE_SECONDS} s."
    )
    if not detections:
        st.caption("No detection matches the filters.")
        return
    event = st.dataframe(
        table_data(detection_rows(detections), DETECTION_COLUMNS),
        hide_index=True,
        width="stretch",
        height=TABLE_HEIGHT if len(detections) > FULL_ROWS else "auto",
        column_config=column_config(DETECTION_COLUMNS),
        key=KEY_TABLE,
        on_select="rerun",
        selection_mode="single-row",
    )
    st.caption(SELECT_HINT)
    _acknowledge_all(backend, detections)
    rows = list(event.selection.rows)
    if rows and 0 <= rows[0] < len(detections):
        _card(backend, detections[rows[0]])


def _acknowledge_all(backend: Backend, detections: Sequence[Detection]) -> None:
    """A confirmed bulk acknowledgement of the open findings in the table."""
    open_uids = [item["finding_uid"] for item in detections if not item["acknowledged"]]
    if not open_uids:
        return
    count = fmt_group(len(open_uids))
    with st.popover(f"Acknowledge all shown ({count})", disabled=backend.acks is None):
        st.caption(
            f"This acknowledges the {count} open findings in the table as "
            f"{ACKNOWLEDGED_BY}. It cannot be undone from the dashboard."
        )
        st.button(
            f"Acknowledge {count} findings",
            key=KEY_ACK_ALL,
            on_click=acknowledge_all,
            args=(backend, open_uids),
            disabled=backend.acks is None,
            help=None if backend.acks is not None else NO_WRITER,
        )


def _show_message() -> None:
    """Show, once, the outcome an acknowledge callback left behind."""
    message = st.session_state.pop(KEY_MESSAGE, None)
    if message is None:
        return
    kind, text = message
    if kind == "success":
        st.success(text)
    elif kind == "warning":
        st.warning(text)
    else:
        st.error(text)


def _opt(value: object) -> str | None:
    """Return a filter value as an optional string."""
    return value if isinstance(value, str) else None


def _flag(value: object) -> bool | None:
    """Return a filter value as an optional bool."""
    return value if isinstance(value, bool) else None


DETECTION_COLUMNS = [
    ("severity", "Severity"),
    ("rule", "Detection"),
    ("title", "Finding"),
    ("status", "Status"),
    ("time", "Last seen"),
    ("count", "Count"),
    ("run", "Run"),
    ("session", "Session"),
    ("ack", "Acknowledged"),
    ("push", "Push"),
]


def ack_word(item: Detection) -> str:
    """Return the acknowledged state as words (never colour alone)."""
    if item["acknowledged"]:
        who = item["acknowledged_by"] or "someone"
        return f"● acknowledged by {who}"
    return "○ open"


def detection_rows(detections: Sequence[Detection]) -> list[dict[str, object]]:
    """Return the table rows of a detection list."""
    return [
        {
            "severity": status_label(severity_of(item)),
            "rule": f"{item['analytic_uid']} · {item['analytic_name']}",
            "title": item["finding_title"],
            "status": status_label(item["status"]),
            "time": fmt_time(item["last_seen_time"] or item["time"]),
            "count": item["count"],
            "run": item["run_id"] or DASH,
            "session": short_id(item["session_id"]) or DASH,
            "ack": ack_word(item),
            "push": item["push_decision"],
        }
        for item in detections
    ]


def evidence_links(item: Detection) -> None:
    """Links to a detection's page, its run, and its session."""
    with st.container(horizontal=True):
        link("anomalies", "Evidence and details", finding=item["finding_uid"])
        if item["run_key"]:
            run_label = item["run_id"] or short_id(item["run_key"])
            link("run", f"Run {run_label}", run=item["run_key"])
        if item["session_id"]:
            link(
                "session",
                f"Session {short_id(item['session_id'])}",
                session=item["session_id"],
            )


def _card(backend: Backend, item: Detection) -> None:
    """The selected finding: severity, title, rule, evidence links, acknowledge."""
    with st.container(border=True):
        with st.container(horizontal=True, vertical_alignment="center"):
            status_badge(severity_of(item))
            when = md_escape(fmt_time(item["time"]))
            st.markdown(
                f"**{md_escape(item['finding_title'])}** · "
                f"{md_escape(item['analytic_uid'])} · {when}"
            )
        st.markdown(md_escape(item["message"], limit=MAX_PROSE_CHARS))
        evidence_links(item)
        if item["acknowledged"]:
            st.caption(
                md_escape(f"{ack_word(item)} at {fmt_time(item['acknowledged_at'])}")
            )
        else:
            st.button(
                "Acknowledge",
                key=f"ack-{item['finding_uid']}",
                on_click=acknowledge,
                args=(backend, item["finding_uid"]),
                disabled=backend.acks is None,
                help=None if backend.acks is not None else NO_WRITER,
            )


def _detail(backend: Backend, finding_uid: str) -> None:
    """One detection's evidence: event ids, tables, parameters, and links."""
    try:
        item = fetch("The detection", lambda: backend.queries.detection(finding_uid))
    except QueryFailed:
        return
    if item is None:
        st.warning("No detection has this id.")
        return
    evidence = item["evidence"]
    with st.container(border=True):
        heading(item["finding_title"], tip="The finding this page was opened for.")
        with st.container(horizontal=True, vertical_alignment="center"):
            status_badge(severity_of(item))
            rule = md_escape(f"{item['analytic_uid']} {item['analytic_name']}")
            st.markdown(
                f"{md_escape(status_label(item['status']))} · {rule} · "
                f"tier {fmt_group(item['tier'])} · {md_escape(ack_word(item))}"
            )
        st.markdown(md_escape(item["message"], limit=MAX_PROSE_CHARS))
        facts = [
            f"First seen {fmt_time(item['first_seen_time'])}",
            f"last seen {fmt_time(item['last_seen_time'])}",
            f"count {fmt_group(item['count'])}",
            f"push decision {item['push_decision'] or DASH}",
        ]
        st.caption(md_escape(" · ".join(facts)))
        evidence_links(item)
        table(
            [{"event": event_id} for event_id in evidence["event_ids"]],
            [("event", "Evidence event id")],
            caption=f"Evidence tables: {', '.join(evidence['tables']) or DASH}",
        )
        params = evidence["params"]
        table(
            [{"name": name, "value": value} for name, value in params.items()],
            [("name", "Parameter"), ("value", "Value")],
        )
