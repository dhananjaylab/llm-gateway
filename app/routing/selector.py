"""
Route variant selector (Phase 12b, docs/phase12/PHASE12_KICKOFF_SCOPING.md G3/G7).

Sits between `FallbackRouter.resolve_chain` and `execute_non_streaming` in the chat path and may return a
different chain. Nothing in app/resilience is touched: the candidate is simply put in front of the tier's own
chain, so if the candidate is down, slow to the point of failing, or its circuit is open, the request is
served
by the normal chain exactly as it would have been (and counted as a candidate failure for the guard).

Pure and I/O-free: one hash and a dict lookup. Variant assignment is deterministic in (run, key): the same
sticky key or request id always lands on the same side for the life of a run.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass

SYSTEM_TEAM_PREFIX = "system-"


@dataclass(frozen=True, slots=True)
class Selection:
    tier: str
    run_id: str
    variant: str  # baseline | candidate
    candidate: str
    chain: list[str]


def bucket(run_id: str, key: str) -> float:
    """Uniform in [0, 1), stable for (run_id, key)."""
    digest = hashlib.sha256(f"{run_id}:{key}".encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


class RouteVariantSelector:
    def __init__(self, store) -> None:
        self._store = store

    def select(
        self, *, team_id: str, route: str, chain: list[str], key: str | None = None
    ) -> Selection | None:
        """None = no canary applies (no header, chain untouched)."""
        if team_id.startswith(SYSTEM_TEAM_PREFIX):
            return None
        canary = self._store.get_active(route)
        if canary is None or not chain or chain[0] == canary.candidate:
            return None
        in_canary = bucket(canary.run_id, key or uuid.uuid4().hex) < canary.weight
        if not in_canary:
            return Selection(route, canary.run_id, "baseline", canary.candidate, chain)
        return Selection(
            route,
            canary.run_id,
            "candidate",
            canary.candidate,
            [canary.candidate] + [c for c in chain if c != canary.candidate],
        )
