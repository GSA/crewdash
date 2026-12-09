"""The crew-dash Streamlit dashboard (``crewdash-svc ui``).

``register(subparsers)`` adds the ``ui`` entry point to ``crewdash-svc``
(``contracts/cli.yaml``). Its handler starts Streamlit on ``app.py``, listening
on the bind host and UI port from the shared settings (``crewdash.config``),
never on a literal address. Streamlit itself is imported only when the handler
runs, so importing this package (as ``crewdash.svc`` does in every container)
stays cheap.

The pages read only through the ``queries`` and ``graphs`` Protocols
(``crewdash.ui.backend``); usage statistics stay off (``config/streamlit.toml``,
and the launch flag below as a second guard).
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final, Protocol

from crewdash.config import Settings, load_settings

ENTRY_POINT: Final[str] = "ui"
APP_PATH: Final[Path] = Path(__file__).resolve().parent / "app.py"


class SubParsers(Protocol):  # pylint: disable=too-few-public-methods
    """The part of ``argparse``'s sub-parser action that ``register`` uses."""

    def add_parser(self, name: str, **kwargs: Any) -> argparse.ArgumentParser:
        """Add and return a sub-command parser."""


def streamlit_args(settings: Settings) -> list[str]:
    """Return the ``streamlit`` command-line arguments for the configured app."""
    return [
        "run",
        str(APP_PATH),
        "--server.address",
        settings.bind_host,
        "--server.port",
        str(settings.ports.ui),
        "--browser.gatherUsageStats",
        "false",
    ]


def _start_streamlit(args: list[str]) -> int:
    """Run Streamlit's command-line entry point in this process."""
    from streamlit.web import cli  # pylint: disable=import-outside-toplevel

    cli.main.main(args=args, prog_name="streamlit", standalone_mode=False)
    return 0


def run(
    namespace: argparse.Namespace,
    *,
    starter: Callable[[list[str]], int] = _start_streamlit,
    settings: Settings | None = None,
) -> int:
    """Handler of ``crewdash-svc ui``: serve the dashboard until stopped."""
    del namespace  # the entry point takes no options of its own
    return starter(streamlit_args(settings or load_settings()))


def register(subparsers: SubParsers) -> None:
    """Add the ``ui`` entry point to ``crewdash-svc``.

    The handler is stored as ``func`` and takes the parsed namespace; the
    ``crewdash.svc`` dispatch convention.
    """
    parser = subparsers.add_parser(
        ENTRY_POINT, help="Serve the Streamlit dashboard on the UI port."
    )
    parser.set_defaults(func=run)
