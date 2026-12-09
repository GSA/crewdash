"""Pages, stable URLs, and query-parameter drill-down links of the dashboard.

Every page is a script under ``screens/`` that ``st.navigation`` runs, with a
fixed URL path, so a drill-down URL such as ``/run?run=<run_key>`` or
``/step?run=<run_key>&step=<step_id>`` is stable and can be bookmarked.
Links between pages are ``st.page_link`` calls with ``query_params``; their
labels pass through ``md_escape`` because they come from data.

Query parameters come from the browser, so each one is checked against a
pattern before it reaches a query; an invalid value is reported and ignored.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final
from urllib.parse import urlencode

import streamlit as st

from crewdash.ui.text import md_escape


@dataclass(frozen=True)
class PageSpec:
    """One dashboard page: its key, script (relative to app.py), title, and URL path."""

    key: str
    script: str
    title: str
    url_path: str


PAGES: Final[tuple[PageSpec, ...]] = (
    PageSpec("overview", "screens/overview.py", "Overview", "overview"),
    PageSpec("workflow", "screens/workflow.py", "Workflow", "workflow"),
    PageSpec("run", "screens/run.py", "Run", "run"),
    PageSpec("step", "screens/step.py", "Step", "step"),
    PageSpec("session", "screens/session.py", "Session", "session"),
    PageSpec("anomalies", "screens/anomalies.py", "Anomalies", "anomalies"),
    PageSpec("health", "screens/health.py", "Health", "health"),
)
"""Pages in navigation order; the first is the default page, served at ``/``."""

PAGE_BY_KEY: Final[Mapping[str, PageSpec]] = MappingProxyType(
    {page.key: page for page in PAGES}
)
DEFAULT_PAGE: Final[str] = PAGES[0].key

KEY_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{16}$")
ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
STEP_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")

PARAM_PATTERNS: Final[Mapping[str, re.Pattern[str]]] = MappingProxyType(
    {
        "workflow": KEY_PATTERN,
        "run": KEY_PATTERN,
        "step": STEP_PATTERN,
        "session": ID_PATTERN,
        "finding": ID_PATTERN,
    }
)
"""Query parameters of the drill-down URLs and the pattern each must match."""


def valid_param(name: str, value: object) -> bool:
    """Return True when ``value`` is a well-formed value of parameter ``name``."""
    pattern = PARAM_PATTERNS.get(name)
    return pattern is not None and isinstance(value, str) and bool(pattern.match(value))


def param(name: str) -> str | None:
    """Return a checked query parameter of the current URL, or None when absent.

    An invalid value is reported with a warning and treated as absent.
    """
    raw = st.query_params.get(name)
    if raw is None or raw == "":
        return None
    if not valid_param(name, raw):
        st.warning(f"Ignored the {name} parameter: it is not a valid identifier.")
        return None
    return raw


def link_params(**params: str | None) -> dict[str, str]:
    """Return the well-formed, non-empty parameters of a drill-down link."""
    return {
        name: value
        for name, value in params.items()
        if value is not None and valid_param(name, value)
    }


def page_url(page: str, **params: str | None) -> str | None:
    """Return the URL of ``page`` carrying ``params``, for a link column in a table.

    None when a required identifier is malformed, so a table cell holds no
    broken link.
    """
    spec = PAGE_BY_KEY[page]
    query = link_params(**params)
    wanted = {name for name, value in params.items() if value}
    if wanted - set(query):
        return None
    path = "/" if page == DEFAULT_PAGE else f"/{spec.url_path}"
    return f"{path}?{urlencode(query)}" if query else path


def link(page: str, label: object, **params: str | None) -> None:
    """Draw a link to ``page`` carrying ``params`` as query parameters.

    A link whose required identifier is malformed is drawn as plain text, so a
    bad value from the store never produces a broken URL.
    """
    spec = PAGE_BY_KEY[page]
    query = link_params(**params)
    wanted = {name for name, value in params.items() if value}
    if wanted - set(query):
        st.caption(md_escape(label))
        return
    st.page_link(spec.script, label=md_escape(label), query_params=query or None)
