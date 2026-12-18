"""``crewdash-svc admin client-token``: client tokens for run uploads.

* ``new --name <n> [--scope <s>]``: register a token and write it, once, to
  ``<data home>/client-tokens/<n>.token`` (0600) for the operator to hand to
  the client (``setup.sh install --client <host> --token-file <file>``). The
  scope is the project name the client's runs appear under (default: the
  name). Only the token's SHA-256 is kept in the registry.
* ``list``: the registered tokens, without secrets.
* ``revoke --name <n>``: stop accepting a token; its uploaded runs stay.

The registry is ``tokens/client_tokens.json``
(``crewdash.common.client_tokens``); the intake reloads it when it changes.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Final

from crewdash.admin.common import data_home_from_env
from crewdash.common.client_tokens import TokenError, issue, load, registry_path, revoke
from crewdash.intake.seams import SubParsers

HANDOFF_DIR: Final[str] = "client-tokens"
"""Where ``new`` writes the token for the operator (not read by any service)."""


def _new(args: argparse.Namespace) -> int:
    home = Path(args.data_home)
    try:
        token, entry = issue(registry_path(home), args.name, args.scope)
    except TokenError as exc:
        print(f"client-token: {exc}", file=sys.stderr)
        return 2
    folder = home / HANDOFF_DIR
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = folder / f"{entry.name}.token"
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(token + "\n")
    print(
        json.dumps(
            {
                "name": entry.name,
                "scope": entry.scope,
                "token_file": f"{HANDOFF_DIR}/{entry.name}.token",
            }
        )
    )
    return 0


def _list(args: argparse.Namespace) -> int:
    tokens = load(registry_path(Path(args.data_home)))
    print(
        json.dumps(
            [
                {
                    "name": token.name,
                    "scope": token.scope,
                    "created_at": token.created_at,
                    "revoked_at": token.revoked_at,
                }
                for token in tokens
            ]
        )
    )
    return 0


def _revoke(args: argparse.Namespace) -> int:
    home = Path(args.data_home)
    try:
        entry = revoke(registry_path(home), args.name)
    except TokenError as exc:
        print(f"client-token: {exc}", file=sys.stderr)
        return 2
    handoff = home / HANDOFF_DIR / f"{entry.name}.token"
    handoff.unlink(missing_ok=True)
    print(json.dumps({"name": entry.name, "revoked_at": entry.revoked_at}))
    return 0


def register(tasks: SubParsers[argparse.ArgumentParser]) -> None:
    """Add the ``client-token`` task and its actions."""
    parser = tasks.add_parser(
        "client-token", help="manage client tokens for run uploads from client installs"
    )
    parser.add_argument("--data-home", default=str(data_home_from_env()), metavar="DIR")
    actions = parser.add_subparsers(dest="action", metavar="<action>")
    actions.required = True
    new = actions.add_parser("new", help="register a token and write it once for hand-over")
    new.add_argument("--name", required=True)
    new.add_argument("--scope", default=None, help="project name for the client's runs")
    new.set_defaults(func=_new)
    listing = actions.add_parser("list", help="list tokens (no secrets)")
    listing.set_defaults(func=_list)
    gone = actions.add_parser("revoke", help="stop accepting a token")
    gone.add_argument("--name", required=True)
    gone.set_defaults(func=_revoke)
