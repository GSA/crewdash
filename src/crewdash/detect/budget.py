"""The alert budget and the daily digest .

* high pushes immediately;
* medium pushes up to ``alerts.medium_pushed_per_day`` (3) a day in total, then
  joins the digest;
* low goes to the daily digest; info stays on the dashboard;
* at most ``alerts.max_pushed_per_day`` (5) pushed alerts a day across all
  rules; a high alert past that cap joins the digest;
* a rule's own ``budget.max_per_day``, when set, sends its alerts past the cap
  to the digest.

Days are UTC calendar days. Decisions are made once, when a finding is first
written; an update of the same finding keeps its decision. The digest is the
set of that day's ``push_decision = 'digest'`` rows; ``digest_summary`` groups
them for the API and the notifier.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Final

PUSH: Final[str] = "push"
DIGEST: Final[str] = "digest"
DASHBOARD: Final[str] = "dashboard"


@dataclass
class AlertBudget:
    """Daily push counters and the routing decision for each new finding."""

    max_pushed_per_day: int = 5
    medium_pushed_per_day: int = 3
    pushed: Counter[date] = field(default_factory=Counter)
    medium_pushed: Counter[date] = field(default_factory=Counter)
    per_rule: Counter[tuple[date, str]] = field(default_factory=Counter)

    def decide(
        self,
        severity: str,
        when: datetime,
        rule_id: str = "",
        rule_max_per_day: int | None = None,
    ) -> str:
        """Return ``push``, ``digest``, or ``dashboard`` and count the decision."""
        day = when.date()
        self.per_rule[(day, rule_id)] += 1
        if severity == "info":
            return DASHBOARD
        over_rule_cap = (
            rule_max_per_day is not None
            and self.per_rule[(day, rule_id)] > rule_max_per_day
        )
        if severity == "low" or over_rule_cap:
            return DIGEST
        if self.pushed[day] >= self.max_pushed_per_day:
            return DIGEST
        if severity == "medium":
            if self.medium_pushed[day] >= self.medium_pushed_per_day:
                return DIGEST
            self.medium_pushed[day] += 1
        self.pushed[day] += 1
        return PUSH

    def restore(self, rows: Iterable[Mapping[str, Any]]) -> None:
        """Rebuild today's counters from stored rows (``time``, ``push_decision``).

        Called at service start so a restart does not reset the daily caps.
        """
        for row in rows:
            when = row.get("time")
            if not isinstance(when, datetime):
                continue
            day = when.date()
            self.per_rule[(day, str(row.get("analytic_uid", "")))] += 1
            if row.get("push_decision") == PUSH:
                self.pushed[day] += 1
                if str(row.get("severity", "")).lower() == "medium":
                    self.medium_pushed[day] += 1


def digest_summary(rows: Iterable[Mapping[str, Any]], day: date) -> dict[str, Any]:
    """Group one day's digest rows by rule and severity (meta values only)."""
    by_rule: dict[str, list[str]] = defaultdict(list)
    by_severity: Counter[str] = Counter()
    for row in rows:
        when = row.get("time")
        stamp = when.date() if isinstance(when, datetime) else None
        if stamp is None and isinstance(when, str) and len(when) >= 10:
            stamp = date.fromisoformat(when[:10])
        if stamp != day or row.get("push_decision") != DIGEST:
            continue
        by_rule[str(row.get("analytic_uid", ""))].append(str(row.get("finding_uid")))
        by_severity[str(row.get("severity", ""))] += 1
    return {
        "day": day.isoformat(),
        "total": sum(len(v) for v in by_rule.values()),
        "by_rule": {k: sorted(v) for k, v in sorted(by_rule.items())},
        "by_severity": dict(sorted(by_severity.items())),
    }
