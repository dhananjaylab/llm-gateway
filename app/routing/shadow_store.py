"""
Shadow rules (Phase 12a): which candidate model a route is mirrored to, and how often.

One Redis hash `routing:shadow`, field = the route exactly as clients request it (a tier name or a
`provider:model` id), value = JSON `ShadowRule`. Written only through the audited admin API; every pod
re-reads it on an interval (and the pod that handled a write updates immediately), so `get()` on the
request path is a dict lookup with no I/O.

Aggregates and configuration only: nothing here ever holds prompt or response content.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time

from pydantic import BaseModel, Field, field_validator

logger = logging.getLogger("gateway.routing.shadow")

RULES_KEY = "routing:shadow"


class ShadowRuleIn(BaseModel):
    candidate: str = Field(min_length=3, max_length=200)  # provider:model
    rate: float | None = Field(default=None, gt=0.0, le=1.0)  # None = SHADOW_DEFAULT_RATE
    enabled: bool = True

    @field_validator("candidate")
    @classmethod
    def _provider_qualified(cls, v: str) -> str:
        provider, sep, model = v.partition(":")
        if not sep or not provider or not model:
            raise ValueError("candidate must be a provider-qualified model id like 'openai:gpt-5.4'")
        return v


class ShadowRule(ShadowRuleIn):
    route: str
    updated_at: float
    updated_by: str


class ShadowRuleStore:
    def __init__(self, *, redis, refresh_seconds: float = 15.0) -> None:
        self._redis = redis
        self._refresh_seconds = refresh_seconds
        self._rules: dict[str, ShadowRule] = {}
        self._task: asyncio.Task | None = None

    # -- request path (no I/O) ---------------------------------------------------
    def get(self, route: str) -> ShadowRule | None:
        rule = self._rules.get(route)
        return rule if rule is not None and rule.enabled else None

    def all(self) -> list[ShadowRule]:
        return sorted(self._rules.values(), key=lambda r: r.route)

    # -- admin -------------------------------------------------------------------
    async def put(self, route: str, body: ShadowRuleIn, *, actor: str) -> ShadowRule:
        rule = ShadowRule(**body.model_dump(), route=route, updated_at=time.time(), updated_by=actor)
        await self._redis.hset(RULES_KEY, route, rule.model_dump_json())
        self._rules[route] = rule
        return rule

    async def delete(self, route: str) -> bool:
        removed = await self._redis.hdel(RULES_KEY, route)
        self._rules.pop(route, None)
        return bool(removed)

    async def read(self, route: str) -> ShadowRule | None:
        raw = await self._redis.hget(RULES_KEY, route)
        return self._parse(route, raw) if raw else None

    # -- sync ----------------------------------------------------------------------
    @staticmethod
    def _parse(route: str, raw) -> ShadowRule | None:
        try:
            return ShadowRule.model_validate_json(raw)
        except ValueError:
            logger.warning("unreadable shadow rule for %r ignored", route)
            return None

    async def refresh(self) -> None:
        try:
            raw = await self._redis.hgetall(RULES_KEY)
        except Exception:
            logger.warning("shadow rules refresh failed (keeping previous rules)", exc_info=True)
            return
        rules = {}
        for route, value in raw.items():
            rule = self._parse(route, value)
            if rule is not None:
                rules[route] = rule
        self._rules = rules

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="shadow-rules-refresh")

    async def _loop(self) -> None:
        while True:
            await self.refresh()
            await asyncio.sleep(self._refresh_seconds)

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
