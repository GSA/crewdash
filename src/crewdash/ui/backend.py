"""The UI's only data seam: the ``queries`` and ``graphs`` Protocols.

The dashboard reads through ``crewdash.queries`` (the ``Queries`` and
``AckWriter`` Protocols of ``contracts/interfaces.py``) and builds graphs
through ``crewdash.graphs`` (the ``Graphs`` Protocol), and through nothing
else. Tests install a fake that implements the Protocols with ``install``.

Without an installed backend, ``get_backend`` imports the two packages lazily
and builds ``crewdash.queries.ClickHouseQueries.from_settings(load_settings())``
(which implements both ``Queries`` and ``AckWriter``) and
``crewdash.graphs.MermaidGraphs()``. Construction opens no connection (the
query client connects on first use). The built backend is kept for the life of
the process, so live fragments do not rebuild it every two seconds.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from types import ModuleType
from typing import TYPE_CHECKING, Final

from crewdash.config import ConfigError, load_settings

if TYPE_CHECKING:
    from contracts.interfaces import AckWriter, Graphs, Queries

QUERIES_MODULE: Final[str] = "crewdash.queries"
GRAPHS_MODULE: Final[str] = "crewdash.graphs"


class BackendUnavailable(RuntimeError):
    """Raised when the query or graph package cannot be loaded or configured."""


@dataclass(frozen=True)
class Backend:
    """The read side (``queries``), graph builder (``graphs``), and optional acks."""

    queries: Queries
    graphs: Graphs
    acks: AckWriter | None = None


_STATE: dict[str, Backend] = {}


def install(backend: Backend) -> None:
    """Use ``backend`` for every page until ``reset`` is called."""
    _STATE["installed"] = backend


def reset() -> None:
    """Forget an installed or built backend; the next call builds it again."""
    _STATE.clear()


def _import(name: str) -> ModuleType:
    """Import a package by name (a seam for tests)."""
    return importlib.import_module(name)


def _load_default() -> Backend:
    """Build the real backend from ``crewdash.queries`` and ``crewdash.graphs``."""
    try:
        queries_module = _import(QUERIES_MODULE)
        graphs_module = _import(GRAPHS_MODULE)
    except ImportError as exc:
        missing = exc.name or "a module"
        raise BackendUnavailable(f"{missing} cannot be imported") from exc
    try:
        settings = load_settings()
    except ConfigError as exc:
        raise BackendUnavailable(f"the settings are invalid: {exc}") from exc
    queries = queries_module.ClickHouseQueries.from_settings(settings)
    graphs = graphs_module.MermaidGraphs()
    return Backend(queries=queries, graphs=graphs, acks=queries)


def get_backend() -> Backend:
    """Return the installed backend, else the real one (built once)."""
    installed = _STATE.get("installed")
    if installed is not None:
        return installed
    built = _STATE.get("default")
    if built is None:
        built = _load_default()
        _STATE["default"] = built
    return built
