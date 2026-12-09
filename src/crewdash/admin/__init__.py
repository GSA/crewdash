"""``crewdash-svc admin <task>``: the setup logic, written once for every platform.

The host scripts (``scripts/setup.sh``, ``scripts/setup.ps1``, and the
teardown pair ``scripts/teardown.sh``, ``scripts/teardown.ps1``) only run
``docker`` commands (the teardown also ``claude plugin``); every step that
needs logic runs here, in the one-shot admin container. Tasks, in
``contracts/cli.yaml`` order:

* ``render``, ``secrets``, ``checks``, ``doctor``: this package;
* ``backfill``, ``backup``, ``restore``, ``audit-verify``: dispatched to the
  modules ``contracts/interfaces.py`` ``ADMIN_TASK_MODULES`` names. Their
  parsers are pass-through placeholders here and each module is imported only
  when its task runs, so building the ``crewdash-svc`` parser never imports
  another service's code and works before that service is installed.

Convention (``crewdash.svc``): every command sets ``func`` with
``parser.set_defaults(func=handler)``; the handler takes the parsed namespace
and returns the exit status (None counts as 0).
"""

from __future__ import annotations

import argparse
import importlib
import sys
from collections.abc import Callable, Sequence
from typing import Final

from crewdash.admin import checks, doctor, render, secrets
from crewdash.intake.seams import SubParsers, interfaces

__all__ = ["register", "dispatch"]

Handler = Callable[[argparse.Namespace], int]

OWN_TASKS: Final[dict[str, Callable[[SubParsers[argparse.ArgumentParser]], None]]] = {
    "render": render.register,
    "secrets": secrets.register,
    "checks": checks.register,
    "doctor": doctor.register,
}
_PASS_THROUGH_PREFIX: Final[str] = "\x00"
"""A prefix no argument uses, so every argument reaches the delegated parser."""


def admin_tasks() -> tuple[tuple[str, str], ...]:
    """Return ``(task, module)`` pairs in contract order."""
    contract = interfaces()
    modules = contract.ADMIN_TASK_MODULES
    return tuple((str(task), str(modules[task])) for task in contract.ADMIN_TASKS)


def dispatch(task: str, module_name: str, argv: Sequence[str]) -> int:
    """Import ``module_name``, let it register ``task``, parse ``argv``, and run it."""
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name and module_name.startswith(exc.name):
            print(
                f"admin {task}: {module_name} is not part of this image",
                file=sys.stderr,
            )
            return 1
        raise
    parser = argparse.ArgumentParser(prog="crewdash-svc admin")
    tasks = parser.add_subparsers(dest="admin_task", metavar="<task>")
    module.register(tasks)
    namespace = parser.parse_args([task, *argv])
    func = getattr(namespace, "func", None)
    if not callable(func):
        print(f"admin {task}: {module_name} registered no handler", file=sys.stderr)
        return 1
    status = func(namespace)
    # svc convention: a handler returns the exit code; None counts as 0.
    return 0 if status is None else int(status)


def _delegate(task: str, module_name: str) -> Handler:
    """Return the handler that runs a delegated task."""

    def handler(args: argparse.Namespace) -> int:
        return dispatch(task, module_name, list(args.task_args))

    return handler


def register(subparsers: SubParsers[argparse.ArgumentParser]) -> None:
    """Add ``admin`` and its tasks."""
    parser = subparsers.add_parser(
        "admin",
        help="setup and maintenance tasks for the host script",
        description="Setup and maintenance logic for the crewdash host script.",
    )
    tasks = parser.add_subparsers(dest="admin_task", metavar="<task>")
    tasks.required = True
    for task, module_name in admin_tasks():
        own = OWN_TASKS.get(task)
        if own is not None:
            own(tasks)
            continue
        delegated = tasks.add_parser(
            task,
            help=f"runs {module_name}",
            add_help=False,
            prefix_chars=_PASS_THROUGH_PREFIX,
        )
        delegated.add_argument("task_args", nargs="*")
        delegated.set_defaults(func=_delegate(task, module_name))
