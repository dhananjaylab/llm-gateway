"""
Phase 10d: pure analysis of the load generator's log, kept out of the
cluster-driving test so it can be unit-tested without a cluster.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field


@dataclass(frozen=True)
class WindowStats:
    total: int
    final_failed: int
    retried: int  # first attempt failed but the retry succeeded
    failures: Counter = field(default_factory=Counter)  # (status, err) of FINAL failures

    @property
    def retried_fraction(self) -> float:
        return self.retried / self.total if self.total else 0.0

    def describe(self) -> str:
        return (
            f"total={self.total} final_failed={self.final_failed} retried={self.retried} "
            f"({self.retried_fraction:.1%}) failures={dict(self.failures)}"
        )


def parse_records(log_text: str) -> list[dict]:
    """Request records only; the start marker and any non-JSON line are ignored."""
    records = []
    for line in log_text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "ok" in rec and "t" in rec:
            records.append(rec)
    return records


def window_stats(records: list[dict], t0: float, t1: float) -> WindowStats:
    """Requests that STARTED in [t0, t1)."""
    selected = [r for r in records if t0 <= r["t"] < t1]
    failed = [r for r in selected if not r["ok"]]
    retried = [r for r in selected if r["ok"] and r["attempts"] > 1]
    return WindowStats(
        total=len(selected),
        final_failed=len(failed),
        retried=len(retried),
        failures=Counter((r.get("status"), r.get("err")) for r in failed),
    )
