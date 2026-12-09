"""Locate the shared contracts and the app tree from inside the setup code.

The app image keeps the package on ``PYTHONPATH`` at ``/opt/crewdash/src`` with
``contracts/``, ``docker/``, ``config/``, and ``plugins/`` beside ``src/``, the
same layout as a checkout. ``contracts/interfaces.py`` is not a package on the
path, so it is imported by file path, as its own docstring allows.

``CREWDASH_CONTRACTS_DIR`` and ``CREWDASH_SOURCE_DIR`` override the two roots
(tests and unusual layouts).
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import sys
from functools import lru_cache
from pathlib import Path
from types import ModuleType
from typing import Final

SubParsers = argparse._SubParsersAction  # pylint: disable=protected-access
"""The type of ``parser.add_subparsers()``, passed to every ``register``."""

CONTRACTS_ENV: Final[str] = "CREWDASH_CONTRACTS_DIR"
SOURCE_ENV: Final[str] = "CREWDASH_SOURCE_DIR"
_INTERFACES_MODULE: Final[str] = "crewdash_contracts_interfaces"


def source_root() -> Path:
    """Return the app tree that holds ``contracts/``, ``docker/``, and ``config/``."""
    override = os.environ.get(SOURCE_ENV, "")
    if override:
        return Path(override)
    # src/crewdash/intake/seams.py -> parents[3] is the tree root.
    return Path(__file__).resolve().parents[3]


def contracts_dir() -> Path:
    """Return the ``contracts/`` directory."""
    override = os.environ.get(CONTRACTS_ENV, "")
    if override:
        return Path(override)
    return source_root() / "contracts"


@lru_cache(maxsize=1)
def interfaces() -> ModuleType:
    """Import ``contracts/interfaces.py`` by path and return the module."""
    path = contracts_dir() / "interfaces.py"
    spec = importlib.util.spec_from_file_location(_INTERFACES_MODULE, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load the shared interfaces from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[_INTERFACES_MODULE] = module
    spec.loader.exec_module(module)
    return module


def content_twin(value: object) -> tuple[str, int]:
    """Return ``interfaces.content_twin(value)``: the (SHA-256 hex, bytes) twin."""
    twin = interfaces().content_twin(value)
    return (str(twin[0]), int(twin[1]))


def normalize_for_hash(value: object) -> bytes:
    """Return ``interfaces.normalize_for_hash(value)``."""
    return bytes(interfaces().normalize_for_hash(value))
