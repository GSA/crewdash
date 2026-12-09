"""Load ``detections/DET-nn.yaml`` rules and bind each to its detector.

Each file is validated against ``contracts/detection.schema.json``. A rule's
``python: crewdash.detect.<module>:<function>`` key is the single source of
its detector; a rule without one (``stub``) or ``deferred`` does not run.
DET-06 (a host self-check in Pipeline Health) and DET-19 (Tier 4, deferred)
have no detector here.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Final

import yaml

from crewdash.detect.model import Dataset, Finding, ParamValue, iso

Detector = Callable[[Dataset, Mapping[str, Any]], list[Finding]]

RULES_DIR_ENV: Final[str] = "CREWDASH_DETECTIONS_DIR"
"""Optional override of the rules directory (the image or a test may set it)."""

SCHEMA_RELATIVE: Final[str] = "contracts/detection.schema.json"
RULES_RELATIVE: Final[str] = "detections"

NOT_BUILT: Final[Mapping[str, str]] = {
    "DET-06": "host self-check, runs hourly in Pipeline Health",
    "DET-19": "Tier 4 is designed but not built in this run",
}

SEVERITY_ORDER: Final[Mapping[str, int]] = {"info": 0, "low": 1, "medium": 2, "high": 3}


class RuleError(ValueError):
    """Raised when a rule file is invalid or names an unknown detector."""


@dataclass(frozen=True)
class Rule:  # pylint: disable=too-many-instance-attributes
    """One loaded rule."""

    rule_id: str
    title: str
    tier: int
    severity: str
    status: str
    schedule_kind: str
    every_seconds: int | None
    on: tuple[str, ...]
    inputs: tuple[str, ...]
    params: Mapping[str, Any]
    refs: tuple[str, ...]
    budget_route: str
    max_per_day: int | None
    sha256: str
    detector_ref: str | None
    escalation_to: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False)

    @property
    def runnable(self) -> bool:
        """Return True when the rule has a detector and is not disabled."""
        return self.detector_ref is not None and self.status not in (
            "disabled",
            "deferred",
        )

    def detector(self) -> Detector:
        """Import and return the detector function."""
        if self.detector_ref is None:
            raise RuleError(f"{self.rule_id} has no detector in this run")
        return resolve(self.detector_ref)

    def catalog_row(self, loaded_at: datetime) -> dict[str, Any]:
        """Return the ``detections_catalog`` row of this rule."""
        from crewdash.detect.rows import (  # pylint: disable=import-outside-toplevel
            severity_id,
        )

        return {
            "analytic_uid": self.rule_id,
            "title": self.title,
            "tier": self.tier,
            "severity": self.severity,
            "severity_id": severity_id(self.severity),
            "rule_status": self.status,
            "schedule_kind": self.schedule_kind,
            "every_seconds": self.every_seconds,
            "inputs": list(self.inputs),
            "params": json.dumps(
                dict(self.params), sort_keys=True, separators=(",", ":")
            ),
            "refs": list(self.refs),
            "budget_route": self.budget_route,
            "max_per_day": self.max_per_day,
            "rule_sha256": self.sha256,
            "ingested_at": iso(loaded_at),
        }


def resolve(reference: str) -> Detector:
    """Import ``module:function`` under ``crewdash.detect`` and return it."""
    module_name, _sep, function = reference.partition(":")
    if not module_name.startswith("crewdash.detect.") or not function:
        raise RuleError(f"detector outside crewdash.detect: {reference!r}")
    module = importlib.import_module(module_name)
    target = getattr(module, function, None)
    if not callable(target):
        raise RuleError(f"detector not found: {reference!r}")
    detector: Detector = target
    return detector


def find_upward(relative: str, start: Path | None = None) -> Path | None:
    """Return the first ``<ancestor>/<relative>`` that exists, searching upward."""
    here = (start or Path(__file__)).resolve()
    for parent in (here, *here.parents):
        candidate = parent / relative
        if candidate.exists():
            return candidate
    return None


def default_rules_dir() -> Path:
    """Return the rules directory: the override, else the nearest ``detections``."""
    override = os.environ.get(RULES_DIR_ENV, "")
    if override:
        return Path(override)
    found = find_upward(RULES_RELATIVE)
    if found is None:
        raise RuleError("no detections/ directory found; set " + RULES_DIR_ENV)
    return found


def default_schema_path() -> Path | None:
    """Return contracts/detection.schema.json when it is reachable."""
    return find_upward(SCHEMA_RELATIVE)


def _validator(schema_path: Path | None) -> Any:
    """Return a jsonschema validator for the rule schema, or None."""
    if schema_path is None or not schema_path.is_file():
        return None
    import jsonschema  # pylint: disable=import-outside-toplevel

    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    return jsonschema.Draft202012Validator(schema)


def parse_rule(raw: Mapping[str, Any], sha256: str) -> Rule:
    """Build a Rule from a validated mapping."""
    rule_id = str(raw["id"])
    schedule = raw.get("schedule") or {}
    budget = raw.get("budget") or {}
    escalation = raw.get("escalation") or {}
    reference = raw.get("python")
    status = str(raw.get("status", "active"))
    if status == "deferred" or int(raw["tier"]) == 4:
        reference = None
    return Rule(
        rule_id=rule_id,
        title=str(raw.get("title", rule_id)),
        tier=int(raw["tier"]),
        severity=str(raw["severity"]),
        status=status,
        schedule_kind=str(schedule.get("kind", "")),
        every_seconds=(
            int(schedule["every_seconds"]) if "every_seconds" in schedule else None
        ),
        on=tuple(str(item) for item in schedule.get("on", ())),
        inputs=tuple(str(item) for item in raw.get("inputs", ())),
        params=dict(raw.get("params") or {}),
        refs=tuple(str(item) for item in raw.get("refs", ())),
        budget_route=str(budget.get("route", "dashboard")),
        max_per_day=(
            int(budget["max_per_day"])
            if budget.get("max_per_day") is not None
            else None
        ),
        sha256=sha256,
        detector_ref=str(reference) if reference else None,
        escalation_to=str(escalation["to"]) if "to" in escalation else None,
        raw=dict(raw),
    )


def load_rules(
    rules_dir: Path | None = None, schema_path: Path | None = None
) -> list[Rule]:
    """Load, validate, and bind every ``DET-nn.yaml`` in id order."""
    directory = rules_dir or default_rules_dir()
    validator = _validator(schema_path or default_schema_path())
    rules: list[Rule] = []
    for path in sorted(directory.glob("DET-*.yaml")):
        data = path.read_bytes()
        try:
            raw = yaml.safe_load(data)
        except yaml.YAMLError as exc:
            raise RuleError(f"{path.name} is not valid YAML: {exc}") from exc
        if not isinstance(raw, dict):
            raise RuleError(f"{path.name} must hold a mapping")
        if validator is not None:
            errors = sorted(validator.iter_errors(raw), key=lambda e: list(e.path))
            if errors:
                raise RuleError(f"{path.name}: {errors[0].message}")
        if raw.get("id") != path.stem:
            raise RuleError(f"{path.name}: id {raw.get('id')!r} differs from the name")
        rules.append(parse_rule(raw, hashlib.sha256(data).hexdigest()))
    return rules


def runnable(rules: Sequence[Rule], tier: int | None = None) -> list[Rule]:
    """Return the rules with a detector, optionally of one tier."""
    return [r for r in rules if r.runnable and (tier is None or r.tier == tier)]


def params_for_evidence(params: Mapping[str, Any]) -> dict[str, ParamValue]:
    """Return the rule params as evidence-safe JSON scalars and lists."""
    out: dict[str, ParamValue] = {}
    for key, value in params.items():
        if isinstance(value, (str, int, float, bool)) or value is None:
            out[str(key)] = value
        elif isinstance(value, list):
            out[str(key)] = [
                item for item in value if isinstance(item, (str, int, float, bool))
            ]
    return out
