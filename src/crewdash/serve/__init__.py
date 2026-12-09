"""The machine API service, ``crewdash-svc api`` (contracts/cli.yaml).

``register(subparsers)`` adds the ``api`` entry point. The service listens on
``Settings.bind_host`` at ``Settings.ports.api``; FastAPI, uvicorn, and the
query module are imported only when the command runs.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any


def register(subparsers: Any) -> None:
    """Add the ``api`` entry point to ``crewdash-svc``."""
    parser = subparsers.add_parser(
        "api", help="Machine API on the API port (contracts/api.openapi.yaml)."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="crewdash.yaml to read (default: $CREWDASH_CONFIG or the data home).",
    )
    parser.set_defaults(func=run_api)


def build_app(config: Path | None = None) -> Any:
    """Return the API application wired to the configured store."""
    # pylint: disable=import-outside-toplevel
    from crewdash.config import load_settings
    from crewdash.graphs import MermaidGraphs
    from crewdash.queries import ClickHouseQueries
    from crewdash.serve.app import create_app

    settings = load_settings(config)
    return create_app(
        ClickHouseQueries.from_settings(settings),
        MermaidGraphs(),
        allowed_hosts=settings.allowed_hosts,
        port=settings.ports.api,
    )


def run_api(args: argparse.Namespace) -> int:
    """Serve the API until stopped; return the exit code."""
    # pylint: disable=import-outside-toplevel
    import uvicorn

    from crewdash.config import load_settings

    settings = load_settings(args.config)
    uvicorn.run(
        build_app(args.config),
        host=settings.bind_host,
        port=settings.ports.api,
        proxy_headers=False,
        server_header=False,
        log_level="info",
    )
    return 0


__all__ = ["build_app", "register", "run_api"]
