"""Vega-Lite specifications for the dashboard's charts, coloured by the template.

Each builder returns a self-contained spec (data inline) that
``st.vega_lite_chart(spec=..., theme=None)`` draws natively, so no HTML and no
components iframe are involved. Colours come from the template's tokens
(``crewdash.ui.tokens``) and follow its mark specs: bars at most 24 px thick
with a 4 px rounded data end, 2 px lines, markers with a 2 px surface ring, and
solid hairline gridlines. A breakdown's ``scale`` picks the colour job: one hue
for ``nominal``, the ordinal ramp for ``ordinal``, and the reserved status
palette for ``status``. Every status mark also carries its glyph and word as a
direct label and in the tooltip, and every chart is drawn next to a table twin
by ``crewdash.ui.widgets``.

Labels are passed as data values, never as Vega expressions, so Vega renders
them as text. The module has no Streamlit dependency.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from crewdash.ui.text import (
    as_number,
    flatten,
    fmt_duration,
    fmt_group,
    fmt_time,
    iso,
    parse_ts,
    status_key,
    status_label,
)
from crewdash.ui.tokens import ordinal_color, role_color

SCALES: Final[tuple[str, ...]] = ("nominal", "ordinal", "status")
BAR_SIZE: Final[int] = 20
BAR_STEP: Final[int] = 30
LINE_HEIGHT: Final[int] = 220
DATE_FORMAT: Final[str] = "%b %d"
"""Axis label format of a time axis across runs (Vega-Lite time format)."""
MIN_LABEL_SHARE: Final[float] = 0.02
"""A timeline bar carries a tip label only when at least this wide (share of the
drawn window)."""
FONT: Final[str] = 'system-ui, -apple-system, "Segoe UI", sans-serif'
LABEL_LIMIT: Final[int] = 240


@dataclass(frozen=True)
class Bar:
    """One bar of a breakdown: a category label, its value, and an optional status."""

    label: str
    value: float
    status: str | None = None


@dataclass(frozen=True)
class Span:
    """One bar of a timeline: a row label, start and end stamps, and a status."""

    label: str
    start: object
    end: object
    status: str


def base_spec(palette: Mapping[str, str], description: str) -> dict[str, Any]:
    """Return the shared spec frame: description, transparent background, axes."""
    return {
        "description": flatten(description),
        "background": "transparent",
        "config": {
            "font": FONT,
            "view": {"stroke": None},
            "axis": {
                "gridColor": palette["grid"],
                "gridWidth": 1,
                "domainColor": palette["axis"],
                "tickColor": palette["axis"],
                "labelColor": palette["text-secondary"],
                "titleColor": palette["text-secondary"],
                "labelLimit": LABEL_LIMIT,
            },
            "text": {"color": palette["text-secondary"]},
        },
    }


def _literal_color() -> dict[str, Any]:
    """Return a colour encoding that uses each row's ``color`` value as is."""
    return {"field": "color", "type": "nominal", "scale": None, "legend": None}


def _x_axis(field: str, kind: str) -> dict[str, Any]:
    """Return an x encoding; times are laid out and labelled in UTC, as the text is."""
    axis: dict[str, Any] = {"field": field, "type": kind}
    if kind == "temporal":
        axis["scale"] = {"type": "utc"}
    return axis


def _tip_layer(palette: Mapping[str, str], x_field: str, x_type: str) -> dict[str, Any]:
    """Return a text layer that labels each bar at its tip."""
    return {
        "mark": {
            "type": "text",
            "align": "left",
            "baseline": "middle",
            "dx": 6,
            "color": palette["text-secondary"],
        },
        "encoding": {
            "x": _x_axis(x_field, x_type),
            "text": {"field": "tip", "type": "nominal"},
        },
    }


def bar_color(
    palette: Mapping[str, str], scale: str, item: Bar, index: int, count: int
) -> str:
    """Return a bar's colour for its breakdown scale."""
    if scale == "ordinal":
        return ordinal_color(palette, index, count)
    if scale == "status":
        return role_color(palette, status_key(item.status))
    return palette["accent"]


def bar_rows(
    bars: Sequence[Bar], scale: str, palette: Mapping[str, str]
) -> list[dict[str, Any]]:
    """Return the data rows of a bar chart, with colour, tip label, and status."""
    rows: list[dict[str, Any]] = []
    for index, item in enumerate(bars):
        status = status_label(item.status) if scale == "status" else ""
        tip = fmt_group(item.value) + (f"  {status}" if status else "")
        rows.append(
            {
                "label": flatten(item.label),
                "value": item.value,
                "color": bar_color(palette, scale, item, index, len(bars)),
                "tip": tip,
                "status": status,
            }
        )
    return rows


def bar_spec(
    bars: Sequence[Bar],
    *,
    scale: str,
    unit: str,
    palette: Mapping[str, str],
    description: str,
) -> dict[str, Any]:
    """Return a horizontal bar chart with values labelled at the bar tips."""
    scale = scale if scale in SCALES else "nominal"
    tooltip: list[dict[str, Any]] = [
        {"field": "label", "type": "nominal", "title": "Category"},
        {"field": "value", "type": "quantitative", "title": unit or "Count"},
    ]
    if scale == "status":
        tooltip.append({"field": "status", "type": "nominal", "title": "Status"})
    spec = base_spec(palette, description)
    spec.update(
        {
            "data": {"values": bar_rows(bars, scale, palette)},
            "height": {"step": BAR_STEP},
            "encoding": {
                "y": {"field": "label", "type": "nominal", "sort": None, "title": None},
            },
            "layer": [
                {
                    "mark": {"type": "bar", "size": BAR_SIZE, "cornerRadiusEnd": 4},
                    "encoding": {
                        "x": {
                            "field": "value",
                            "type": "quantitative",
                            "title": unit or None,
                        },
                        "color": _literal_color(),
                        "tooltip": tooltip,
                    },
                },
                _tip_layer(palette, "value", "quantitative"),
            ],
        }
    )
    return spec


def points_are_times(points: Sequence[tuple[object, float]]) -> bool:
    """Return True when every x value of a series is an ISO 8601 stamp."""
    return bool(points) and all(parse_ts(x) is not None for x, _ in points)


def _x_value(x: object, temporal: bool) -> str | float | None:
    """Return a series x value as a UTC stamp (temporal) or a number."""
    if temporal:
        moment = parse_ts(x)
        return iso(moment) if moment is not None else None
    return as_number(x)


def line_spec(
    points: Sequence[tuple[object, float]],
    *,
    unit: str,
    palette: Mapping[str, str],
    description: str,
) -> dict[str, Any]:
    """Return a 2 px line with ringed markers; x may be stamps or numbers."""
    temporal = points_are_times(points)
    values = [
        {
            "x": _x_value(x, temporal),
            "y": y,
            "x_label": fmt_time(x) if temporal else fmt_group(x),
            "y_label": fmt_group(y),
        }
        for x, y in points
    ]
    spec = base_spec(palette, description)
    spec.update(
        {
            "data": {"values": values},
            "height": LINE_HEIGHT,
            "mark": {
                "type": "line",
                "strokeWidth": 2,
                "color": palette["accent"],
                "point": {
                    "filled": True,
                    "size": 60,
                    "color": palette["accent"],
                    "stroke": palette["surface-1"],
                    "strokeWidth": 2,
                },
            },
            "encoding": {
                "x": {
                    **_x_axis("x", "temporal" if temporal else "quantitative"),
                    "title": "UTC" if temporal else None,
                    **(
                        {"axis": {"format": DATE_FORMAT, "labelAngle": 0}}
                        if temporal
                        else {}
                    ),
                },
                "y": {"field": "y", "type": "quantitative", "title": unit or None},
                "tooltip": [
                    {"field": "y_label", "type": "nominal", "title": unit or "Value"},
                    {"field": "x_label", "type": "nominal", "title": "Point"},
                ],
            },
        }
    )
    return spec


def span_rows(
    spans: Sequence[Span], now: datetime, palette: Mapping[str, str]
) -> tuple[list[dict[str, Any]], int]:
    """Return timeline data rows and the number of spans left out for lack of a start.

    A span with a start and no end is drawn up to ``now``.
    """
    rows: list[dict[str, Any]] = []
    left_out = 0
    for span in spans:
        start = parse_ts(span.start)
        if start is None:
            left_out += 1
            continue
        end = parse_ts(span.end)
        stop = max(end if end is not None else now, start)
        status = status_label(span.status)
        rows.append(
            {
                "label": flatten(span.label),
                "start": iso(start),
                "end": iso(stop),
                "status": status,
                "tip": status,
                "color": role_color(palette, status_key(span.status)),
                "duration": fmt_duration((stop - start).total_seconds())
                + (" so far" if end is None else ""),
            }
        )
    return rows, left_out


def _label_long_bars(rows: list[dict[str, Any]]) -> None:
    """Blank the tip label of bars shorter than ``MIN_LABEL_SHARE`` of the window."""
    starts = [parse_ts(row["start"]) for row in rows]
    ends = [parse_ts(row["end"]) for row in rows]
    if not rows or any(s is None for s in starts) or any(e is None for e in ends):
        return
    window = (max(e for e in ends if e) - min(s for s in starts if s)).total_seconds()
    if window <= 0:
        return
    for row, start, end in zip(rows, starts, ends, strict=True):
        if start and end and (end - start).total_seconds() < window * MIN_LABEL_SHARE:
            row["tip"] = ""


def timeline_spec(
    spans: Sequence[Span],
    *,
    now: datetime,
    palette: Mapping[str, str],
    description: str,
) -> dict[str, Any]:
    """Return a timeline: one bar per span, coloured and labelled by status.

    Only bars at least ``MIN_LABEL_SHARE`` of the drawn window wide carry a
    status label at their tip; shorter bars keep their status in the tooltip
    and in the table twin, so a dense timeline stays readable.
    """
    rows, _left_out = span_rows(spans, now, palette)
    _label_long_bars(rows)
    spec = base_spec(palette, description)
    spec.update(
        {
            "data": {"values": rows},
            "height": {"step": BAR_STEP},
            "encoding": {
                "y": {"field": "label", "type": "nominal", "sort": None, "title": None},
            },
            "layer": [
                {
                    "mark": {"type": "bar", "size": BAR_SIZE, "cornerRadius": 4},
                    "encoding": {
                        "x": {**_x_axis("start", "temporal"), "title": "UTC"},
                        "x2": {"field": "end"},
                        "color": _literal_color(),
                        "tooltip": [
                            {"field": "label", "type": "nominal", "title": "Item"},
                            {"field": "status", "type": "nominal", "title": "Status"},
                            {
                                "field": "duration",
                                "type": "nominal",
                                "title": "Duration",
                            },
                        ],
                    },
                },
                _tip_layer(palette, "end", "temporal"),
            ],
        }
    )
    return spec
