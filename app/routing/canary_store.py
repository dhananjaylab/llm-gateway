"""
Canary state (Phase 12b, docs/phase12/PHASE12_KICKOFF_SCOPING.md G7/G8).

One Redis hash `routing:canary`, field = the route exactly as clients request it (a tier name or a
`provider:model` id), value = JSON `Canary`. Written only through the audited admin API and by the guard's
rollback; every pod re-reads it on an interval, so `get_active()` on the request path is a dict lookup.

Safety properties (each has a test):
  * automation can only ever move a canary to `rolled_back` (weight 0): the only writers that raise a
  weight are
    admin PUTs;
  * the rollback is an optimistic transaction (WATCH/MULTI), so when several pods decide at once exactly one
    wins and only the winner reports it;
  * triggers are fixed when a run is created and cannot be edited while it runs (no tuning after seeing
  results);
  * if the state cannot be read for ROUTING_STALE_AFTER_SECONDS, or the guard cannot read its counters, the
    canary is treated as weight 0 (`degraded`) -- an unobservable canary receives no traffic.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid

from pydantic import BaseModel, Field, field_validator, model_validator
from redis.exceptions import WatchError

logger = logging.getLogger("gateway.routing.canary")

CANARIES_KEY = "routing:canary"
ROLLED_BACK_GAUGE_SECONDS = 24 * 3600


class CanaryTriggers(BaseModel):
    """Pre-registered rollback triggers. Defaults are the scoping doc's G8 values."""

    error_ratio_max: float = Field(default=1.5, gt=1.0, le=20.0)
    latency_ratio_max: float = Field(default=1.3, gt=1.0, le=20.0)
    quality_gap_min: float = Field(default=0.05, gt=0.0, lt=1.0)
    judge_gap_min: float = Field(default=0.05, gt=0.0, lt=1.0)
    min_samples_error: int = Field(default=50, ge=20, le=100_000)
    min_samples_latency: int = Field(default=50, ge=20, le=100_000)
    min_samples_quality: int = Field(default=100, ge=30, le=100_000)
    window_minutes: int = Field(default=30, ge=5, le=240)
    min_duration_hours: float = Field(default=24.0, ge=0.0, le=720.0)


class CanaryIn(BaseModel):
    candidate: str = Field(min_length=3, max_length=200)  # provider:model
    weight: float | None = Field(default=None, gt=0.0, le=1.0)  # None = ROUTING_CANARY_START_WEIGHT
    triggers: CanaryTriggers | None = None
    acknowledge_rollback: bool = False  # required to start a new run after a rollback

    @field_validator("candidate")
    @classmethod
    def _provider_qualified(cls, v: str) -> str:
        provider, sep, model = v.partition(":")
        if not sep or not provider or not model:
            raise ValueError("candidate must be a provider-qualified model id like 'openai:gpt-5.4'")
        return v


class Rollback(BaseModel):
    trigger: str
    detail: dict
    at: float


class Canary(BaseModel):
    tier: str
    run_id: str
    candidate: str
    weight: float
    state: str  # active | rolled_back | stopped
    triggers: CanaryTriggers
    created_at: float
    created_by: str
    updated_at: float
    updated_by: str
    rollback: Rollback | None = None

    @model_validator(mode="after")
    def _non_active_has_no_weight(self):
        if self.state != "active" and self.weight != 0.0:
            raise ValueError("a canary that is not active has weight 0")
        return self


class CanaryStore:
    def __init__(self, *, redis, settings, metrics=None) -> None:
        self._redis = redis
        self._s = settings
        self._metrics = metrics
        self._canaries: dict[str, Canary] = {}
        self._last_ok: float | None = None
        self._guard_blind = False
        self._published: set[str] = set()
        self._task: asyncio.Task | None = None

    # -- request path (no I/O) -------------------------------------------------------

    @property
    def degraded(self) -> bool:
        """True when canary traffic must be pinned to 0%: state unreadable too long, or the guard is blind."""
        if self._guard_blind:
            return True
        if self._last_ok is None:
            return bool(self._canaries)  # never read yet: nothing to serve from
        return time.monotonic() - self._last_ok > self._s.routing_stale_after_seconds

    def get_active(self, route: str) -> Canary | None:
        c = self._canaries.get(route)
        if c is None or c.state != "active" or c.weight <= 0.0 or self.degraded:
            return None
        return c

    def active(self) -> list[Canary]:
        return [c for c in self._canaries.values() if c.state == "active" and c.weight > 0.0]

    def all(self) -> list[Canary]:
        return sorted(self._canaries.values(), key=lambda c: c.tier)

    def set_guard_blind(self, blind: bool) -> None:
        self._guard_blind = blind
        self._publish_gauges()

    # -- admin writes -------------------------------------------------------------------

    async def read(self, tier: str) -> Canary | None:
        raw = await self._redis.hget(CANARIES_KEY, tier)
        return self._parse(tier, raw) if raw else None

    async def create(self, tier: str, body: CanaryIn, *, weight: float, actor: str) -> Canary:
        now = time.time()
        canary = Canary(
            tier=tier,
            run_id=uuid.uuid4().hex[:12],
            candidate=body.candidate,
            weight=weight,
            state="active",
            triggers=body.triggers or CanaryTriggers(),
            created_at=now,
            created_by=actor,
            updated_at=now,
            updated_by=actor,
        )
        await self._write(canary)
        return canary

    async def set_weight(self, canary: Canary, weight: float, *, actor: str) -> Canary:
        updated = canary.model_copy(update={"weight": weight, "updated_at": time.time(), "updated_by": actor})
        await self._write(updated)
        return updated

    async def stop(self, canary: Canary, *, actor: str) -> Canary:
        updated = canary.model_copy(
            update={"state": "stopped", "weight": 0.0, "updated_at": time.time(), "updated_by": actor}
        )
        await self._write(updated)
        return updated

    async def delete(self, tier: str) -> bool:
        removed = await self._redis.hdel(CANARIES_KEY, tier)
        self._canaries.pop(tier, None)
        self._publish_gauges()
        return bool(removed)

    async def rollback(self, tier: str, run_id: str, *, trigger: str, detail: dict) -> Canary | None:
        """Move an ACTIVE canary of this exact run to rolled_back/weight 0. Returns the new record iff THIS
        call performed the transition (so exactly one pod reports it); None if it was already done, stopped,
        replaced by a newer run, or the transaction kept losing."""
        for _ in range(5):
            async with self._redis.pipeline(transaction=True) as pipe:
                try:
                    await pipe.watch(CANARIES_KEY)
                    raw = await pipe.hget(CANARIES_KEY, tier)
                    current = self._parse(tier, raw) if raw else None
                    if current is None or current.run_id != run_id or current.state != "active":
                        await pipe.unwatch()
                        return None
                    now = time.time()
                    done = current.model_copy(
                        update={
                            "state": "rolled_back",
                            "weight": 0.0,
                            "updated_at": now,
                            "updated_by": "system:canary-guard",
                            "rollback": Rollback(trigger=trigger, detail=detail, at=now),
                        }
                    )
                    pipe.multi()
                    pipe.hset(CANARIES_KEY, tier, done.model_dump_json())
                    await pipe.execute()
                except WatchError:
                    continue
            self._canaries[tier] = done
            self._publish_gauges()
            return done
        return None

    async def _write(self, canary: Canary) -> None:
        await self._redis.hset(CANARIES_KEY, canary.tier, canary.model_dump_json())
        self._canaries[canary.tier] = canary
        self._publish_gauges()

    # -- sync -------------------------------------------------------------------------------

    @staticmethod
    def _parse(tier: str, raw) -> Canary | None:
        try:
            return Canary.model_validate_json(raw)
        except ValueError:
            logger.warning("unreadable canary record for %r ignored", tier)
            return None

    async def refresh(self) -> bool:
        try:
            raw = await self._redis.hgetall(CANARIES_KEY)
        except Exception:
            logger.warning("canary refresh failed (keeping previous state)", exc_info=True)
            self._publish_gauges()
            return False
        found = {}
        for tier, value in raw.items():
            c = self._parse(tier, value)
            if c is not None:
                found[tier] = c
        self._canaries = found
        self._last_ok = time.monotonic()
        self._publish_gauges()
        return True

    def _publish_gauges(self) -> None:
        m = self._metrics
        if m is None:
            return
        m.canary_degraded.set(1.0 if self.degraded else 0.0)
        now = time.time()
        for gone in self._published - set(self._canaries):
            m.canary_weight.labels(tier=gone).set(0.0)
            m.canary_rolled_back.labels(tier=gone).set(0.0)
        self._published = set(self._canaries)
        for tier, c in self._canaries.items():
            m.canary_weight.labels(tier=tier).set(
                c.weight if c.state == "active" and not self.degraded else 0.0
            )
            recent = (
                c.state == "rolled_back" and c.rollback and now - c.rollback.at < ROLLED_BACK_GAUGE_SECONDS
            )
            m.canary_rolled_back.labels(tier=tier).set(1.0 if recent else 0.0)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="canary-refresh")

    async def _loop(self) -> None:
        while True:
            await self.refresh()
            await asyncio.sleep(self._s.routing_refresh_seconds)

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
