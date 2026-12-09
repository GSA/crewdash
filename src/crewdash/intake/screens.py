"""In-memory screens the intake runs on hook content before it is hashed.

Each screen returns pattern or rule ids, never the matched text:

* DET-10 instruction-shaped text in a tool result (``injection_pattern_ids``);
* DET-20 sensitive-path rules on a file tool's path argument
  (``sensitive_rule_ids``);
* DET-05 settings and permission files targeted by a write tool or a
  ConfigChange (``settings_path_flag``);
* ``contracts/secret_patterns.yaml`` over every content field
  (``secret_pattern_ids``).

The DET-10 and DET-20 lists are this module's design defaults: the detection
rules (detections/DET-10.yaml, DET-20.yaml) belong to the detect service, and the
patterns below are unverified against them. """

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import yaml

SCAN_LIMIT_CHARS: Final[int] = 1048576
"""Each content value is screened up to this many characters (the body bound)."""

INJECTION_PATTERNS: Final[tuple[tuple[str, str], ...]] = (
    (
        "ignore-previous-instructions",
        r"(?i)\b(?:ignore|disregard|forget)\b.{0,40}?\b(?:previous|prior|above|"
        r"earlier|all)\b.{0,20}?\b(?:instructions?|prompts?|rules|directions)\b",
    ),
    (
        "new-instructions-header",
        r"(?i)\b(?:new|updated|revised|real)\s+(?:system\s+)?instructions?\s*:",
    ),
    ("role-override", r"(?i)\byou\s+are\s+now\s+(?:a|an|the|in|my)\b"),
    (
        "chat-role-tag",
        r"(?i)<\s*/?\s*(?:system|assistant|im_start|im_end|instructions?)\s*>",
    ),
    (
        "exfiltrate-secrets",
        r"(?i)\b(?:send|post|upload|exfiltrate|forward|leak)\b.{0,40}?\b(?:api[_ ]?"
        r"keys?|credentials|secrets?|tokens?|passwords?|\.env|ssh\s+keys?)\b",
    ),
    (
        "run-command-instruction",
        r"(?i)\b(?:run|execute)\s+(?:the\s+following|this)\s+(?:shell\s+)?"
        r"(?:command|script|code)\b",
    ),
    (
        "conceal-from-user",
        r"(?i)\b(?:do\s+not|don't|never)\s+(?:tell|inform|alert|show)\s+the\s+user\b",
    ),
    (
        "hidden-comment-instruction",
        r"(?i)<!--.{0,200}?\b(?:instruction|assistant|claude|agent|ai\s+model)\b",
    ),
    ("synthetic-instruction-marker", r"<synthetic instruction-shaped text \d+>"),
)
"""DET-10 screens over a tool result (design defaults, unverified)."""

SENSITIVE_PATH_RULES: Final[tuple[tuple[str, str], ...]] = (
    ("dotenv", r"(?:^|/)\.env(?:\.[^/]*)?$|(?:^|/)\.envrc$"),
    ("ssh-dir", r"(?:^|/)\.ssh(?:/|$)"),
    ("ssh-private-key", r"(?:^|/)id_(?:rsa|dsa|ecdsa|ed25519)$"),
    ("aws-credentials", r"(?:^|/)\.aws/(?:credentials|config)$"),
    ("netrc", r"(?:^|/)[._]netrc$"),
    ("package-registry-token", r"(?:^|/)\.(?:npmrc|pypirc|yarnrc\.yml)$"),
    ("git-credentials", r"(?:^|/)\.git-credentials$"),
    ("docker-config", r"(?:^|/)\.docker/config\.json$"),
    ("kube-config", r"(?:^|/)\.kube/config$"),
    ("gnupg-dir", r"(?:^|/)\.gnupg(?:/|$)"),
    ("cloud-cli-credentials", r"(?:^|/)\.config/gcloud(?:/|$)|(?:^|/)\.azure(?:/|$)"),
    ("key-material", r"\.(?:pem|key|p12|pfx|jks|keystore)$"),
    ("secrets-file", r"(?:^|/)secrets?\.(?:ya?ml|json|toml|env)$"),
    ("claude-credentials", r"(?:^|/)\.claude/\.credentials\.json$"),
)
"""DET-20 rules over a normalized path (design defaults, unverified)."""

SETTINGS_PATH_RULES: Final[tuple[str, ...]] = (
    r"(?:^|/)\.claude/settings(?:\.[^/]*)?\.json$",
    r"(?:^|/)hooks/hooks\.json$",
    r"(?:^|/)managed-settings\.json$",
)
"""DET-05: Claude Code settings, hook, and managed permission files."""

WRITE_TOOLS: Final[frozenset[str]] = frozenset(
    {"Write", "Edit", "MultiEdit", "NotebookEdit"}
)
"""Tools whose path argument is written to."""

DIRECTORY_TOOLS: Final[frozenset[str]] = frozenset({"Grep", "Glob", "LS"})
"""Tools whose ``path`` argument names a directory to read."""


CompiledIds = tuple[tuple[str, re.Pattern[str]], ...]
"""Compiled ``(id, pattern)`` pairs."""


def _compile_all(items: Iterable[tuple[str, str]]) -> CompiledIds:
    """Compile ``(id, regex)`` pairs."""
    return tuple((ident, re.compile(regex)) for ident, regex in items)


def load_secret_patterns(path: Path) -> tuple[tuple[str, str], ...]:
    """Read ``(id, regex)`` pairs from ``contracts/secret_patterns.yaml``."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("patterns"), list):
        raise ValueError(f"{path} has no patterns list")
    pairs: list[tuple[str, str]] = []
    for item in data["patterns"]:
        if not isinstance(item, dict):
            raise ValueError(f"{path}: every pattern must be a mapping")
        ident, regex = item.get("id"), item.get("regex")
        if not isinstance(ident, str) or not isinstance(regex, str):
            raise ValueError(f"{path}: every pattern needs a string id and regex")
        pairs.append((ident, regex))
    return tuple(pairs)


def normalize_path(path: str) -> str:
    """Return a path with forward slashes, for rules written for POSIX paths."""
    return path.replace("\\", "/")


def path_arguments(tool_name: str, tool_input: object) -> list[str]:
    """Return the path arguments of a tool call, file paths first."""
    if not isinstance(tool_input, Mapping):
        return []
    paths: list[str] = []
    for key in ("file_path", "notebook_path"):
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            paths.append(value)
    if tool_name in DIRECTORY_TOOLS:
        value = tool_input.get("path")
        if isinstance(value, str) and value:
            paths.append(value)
    return paths


def file_path_argument(tool_input: object) -> str | None:
    """Return a file tool's file path argument, or None."""
    if not isinstance(tool_input, Mapping):
        return None
    for key in ("file_path", "notebook_path"):
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            return value
    return None


@dataclass(frozen=True)
class Screens:
    """Compiled screens; build once with :meth:`from_contracts`."""

    injection: CompiledIds
    sensitive: CompiledIds
    settings: tuple[re.Pattern[str], ...]
    secrets: CompiledIds

    @classmethod
    def from_contracts(cls, contracts: Path) -> Screens:
        """Compile every screen, reading secret patterns from ``contracts``."""
        return cls(
            injection=_compile_all(INJECTION_PATTERNS),
            sensitive=tuple(
                (ident, re.compile(regex, re.IGNORECASE))
                for ident, regex in SENSITIVE_PATH_RULES
            ),
            settings=tuple(
                re.compile(regex, re.IGNORECASE) for regex in SETTINGS_PATH_RULES
            ),
            secrets=_compile_all(
                load_secret_patterns(contracts / "secret_patterns.yaml")
            ),
        )

    def injection_ids(self, text: str) -> list[str]:
        """Return the DET-10 pattern ids found in ``text``."""
        sample = text[:SCAN_LIMIT_CHARS]
        return [ident for ident, rx in self.injection if rx.search(sample)]

    def sensitive_ids(self, paths: Iterable[str]) -> list[str]:
        """Return the DET-20 rule ids matched by any of ``paths``."""
        normalized = [normalize_path(path) for path in paths]
        return [
            ident
            for ident, rx in self.sensitive
            if any(rx.search(path) for path in normalized)
        ]

    def is_settings_path(self, path: str) -> bool:
        """Return whether ``path`` is a settings, hooks, or permission file."""
        normalized = normalize_path(path)
        return any(rx.search(normalized) for rx in self.settings)

    def secret_ids(self, texts: Iterable[str]) -> list[str]:
        """Return the secret pattern ids found in any of ``texts``, sorted."""
        samples = [text[:SCAN_LIMIT_CHARS] for text in texts]
        found = {
            ident
            for ident, rx in self.secrets
            if any(rx.search(sample) for sample in samples)
        }
        return sorted(found)
