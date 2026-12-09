"""The one query module that both the API and the UI use.

``ClickHouseQueries`` implements the ``Queries`` and ``AckWriter`` Protocols of
contracts/interfaces.py with parameterized SQL only, as the read-only reader
user (the acknowledge write as the ack user). Build one with
``ClickHouseQueries.from_settings(load_settings())``.
"""

from __future__ import annotations

from crewdash.queries.client import StoreUnavailable
from crewdash.queries.derive import CanaryClock
from crewdash.queries.reader import SEVERITY_ID, ClickHouseQueries

__all__ = ["SEVERITY_ID", "CanaryClock", "ClickHouseQueries", "StoreUnavailable"]
