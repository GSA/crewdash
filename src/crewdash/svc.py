"""``crewdash-svc``: the single entry point inside the crew-dash app image.

The parser is built from ``contracts/cli.yaml`` (``svc.entry_points``): for
each entry point, in the listed order, the named module is imported lazily
and its ``register(subparsers)`` adds the subcommand. A module registers its
handler with ``parser.set_defaults(func=handler)``, where ``handler`` takes
the parsed ``argparse.Namespace`` and returns the exit status (``None`` counts
as 0).

When the first argument names an entry point, only that module is imported,
so one service's import problem never stops another service from starting. For
``--help`` every module is imported, and one that cannot be is listed as
unavailable with the reason.

``CREWDASH_CLI_CONTRACT`` may point at another copy of the contract;
otherwise ``contracts/cli.yaml`` next to the source tree is used (the image
copies ``contracts/`` to ``/opt/crewdash/contracts``).
"""

from __future__ import annotations

import argparse
import importlib
import logging
import os
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Final

import yaml

LOG = logging.getLogger("crewdash.svc")

CONTRACT_ENV: Final[str] = "CREWDASH_CLI_CONTRACT"
LOG_LEVEL_ENV: Final[str] = "CREWDASH_LOG_LEVEL"
EXIT_USAGE: Final[int] = 2
EXIT_FAILED: Final[int] = 1

Importer = Callable[[str], ModuleType]


class ContractError(RuntimeError):
    """Raised when ``contracts/cli.yaml`` is missing or malformed."""


@dataclass(frozen=True)
class EntryPoint:
    """One ``crewdash-svc`` subcommand and the module that registers it."""

    name: str
    module: str
    description: str


def contract_path(environ: dict[str, str] | None = None) -> Path:
    """Return the path of ``contracts/cli.yaml`` to read."""
    env = os.environ if environ is None else environ
    override = env.get(CONTRACT_ENV, "")
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[2] / "contracts" / "cli.yaml"


def load_entry_points(path: Path | None = None) -> list[EntryPoint]:
    """Read the entry points from the CLI contract, in order."""
    source = path or contract_path()
    try:
        data = yaml.safe_load(source.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ContractError(f"cannot read the CLI contract {source}: {exc}") from exc
    try:
        items = data["svc"]["entry_points"]
        points = [
            EntryPoint(
                name=str(item["name"]),
                module=str(item["module"]),
                description=str(item.get("description", "")),
            )
            for item in items
        ]
    except (KeyError, TypeError) as exc:
        raise ContractError(f"{source} has no valid svc.entry_points: {exc}") from exc
    names = [point.name for point in points]
    if len(set(names)) != len(names):
        raise ContractError(f"{source} lists an entry point twice")
    return points


def _unavailable(reason: str) -> Callable[[argparse.Namespace], int]:
    """Return a handler that reports why a subcommand cannot run."""

    def handler(_args: argparse.Namespace) -> int:
        LOG.error("this entry point is unavailable: %s", reason)
        return EXIT_FAILED

    return handler


def _register(point: EntryPoint, subparsers: Any, importer: Importer) -> str | None:
    """Import one entry point's module and register it; return an error or None."""
    try:
        module = importer(point.module)
        register = getattr(module, "register")
        register(subparsers)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        return f"{point.module}: {type(exc).__name__}: {exc}"
    if point.name not in subparsers.choices:
        return f"{point.module}.register did not add the {point.name!r} subcommand"
    return None


def build_parser(
    argv: Sequence[str] | None = None,
    *,
    points: Sequence[EntryPoint] | None = None,
    importer: Importer = importlib.import_module,
) -> argparse.ArgumentParser:
    """Build the ``crewdash-svc`` parser for ``argv``.

    Only the module of the requested entry point is imported when ``argv``
    names one; otherwise every module is, for the help text.
    """
    entries = list(points) if points is not None else load_entry_points()
    parser = argparse.ArgumentParser(
        prog="crewdash-svc",
        description="crew-dash service entry point (contracts/cli.yaml).",
    )
    subparsers = parser.add_subparsers(dest="command", metavar="<command>")
    args = list(argv or [])
    wanted = args[0] if args and not args[0].startswith("-") else None
    selected = [point for point in entries if point.name == wanted] or entries
    for point in selected:
        problem = _register(point, subparsers, importer)
        if problem is None:
            continue
        LOG.debug("entry point %s unavailable: %s", point.name, problem)
        if point.name not in subparsers.choices:
            stub = subparsers.add_parser(
                point.name, help=f"(unavailable) {point.description}"
            )
            stub.add_argument("rest", nargs=argparse.REMAINDER)
            stub.set_defaults(func=_unavailable(problem))
        else:
            subparsers.choices[point.name].set_defaults(func=_unavailable(problem))
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run ``crewdash-svc`` and return its exit status."""
    logging.basicConfig(
        level=os.environ.get(LOG_LEVEL_ENV, "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    arguments = list(sys.argv[1:] if argv is None else argv)
    try:
        parser = build_parser(arguments)
    except ContractError as exc:
        LOG.error("%s", exc)
        return EXIT_FAILED
    args = parser.parse_args(arguments)
    handler = getattr(args, "func", None)
    if handler is None:
        parser.print_help(sys.stderr)
        return EXIT_USAGE
    status = handler(args)
    return 0 if status is None else int(status)


if __name__ == "__main__":
    sys.exit(main())
