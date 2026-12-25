"""
TeamConfigStore: the Phase 2 replacement for Phase 1's "load teams.yaml
once at startup, never touch it again."

Design (see Phase 2 README, "Config hot-reload" section, for the full
rationale): Redis is the runtime source of truth for team config from the
moment the process boots. `config/teams.yaml` is only the *bootstrap
seed* — `seed_from_yaml_if_empty()` writes it into Redis once, the first
time a fresh deployment starts with no `team_config:*` keys present.
After that, the Admin API (app/api/admin.py) is the only mutation path,
and every gateway instance reads live from Redis.

Redis key schema (extends Document 05's `team_config:{team_id}` HASH):

    team_config:{team_id}        HASH   team_id, api_key_hash, allowed_models
                                         (JSON), rpm_cap, tpm_cap,
                                         budget_cap_usd, budget_period,
                                         priority_tier, policy (JSON),
                                         org_id, semantic_cache_enabled
    team_config:__index__        SET    every known team_id (membership
                                         check for "is Redis empty?" and
                                         enumeration)
    team_key_index:{api_key_hash} STRING team_id  (secondary index so auth
                                         doesn't have to scan every team on
                                         every request — not spelled out
                                         verbatim in Document 05 but a
                                         direct, necessary consequence of
                                         moving the hashed-key lookup from
                                         an in-memory dict scan to Redis)

Hot-reload mechanics: `update_team()` writes Redis, invalidates this
process's local cache immediately, and PUBLISHes on
`gateway:config:changed` so every *other* gateway instance's background
listener (see app/main.py's `_listen_for_config_changes`) invalidates its
own cache within one message round-trip — no polling, no restart. The
local cache itself is a short (2s) TTL read-through cache purely to keep
the hot path (every request calls `get_team`/`team_by_api_key_hash`) off
a Redis round-trip; it is not the source of truth.

PHASE 9B NOTE -- READ BEFORE ADDING ANOTHER TeamConfig FIELD: a new
TOP-LEVEL field on TeamConfig (like `semantic_cache_enabled` below) does
NOT automatically persist or read back from Redis just because it exists
on the model and `update_team()`'s `model_copy(update=patch)` handles it
correctly in memory. `_write_team()` persists an EXPLICIT field list (a
Redis HASH has no schema to introspect), and `_deserialize()` reads an
equally explicit list back out -- both needed to be taught about
`semantic_cache_enabled` by hand, the exact same two-sided change Phase
8's `org_id` needed. `_deserialize()` defaults a missing field to `"0"`
(off) rather than raising, so every team written before Phase 9b shipped
reads back with caching off, not a crash -- same backward-compatibility
shape `org_id`'s `"default-org"` fallback already established.
"""

from __future__ import annotations

import json
import logging
import time

from redis import exceptions as redis_exceptions
from redis.asyncio import Redis

from app.core.config import GatewayConfig, TeamConfig, TeamPolicy

logger = logging.getLogger("gateway.team_store")

# Errors that mean "Redis is not answering right now" (a failover, a restart,
# a network blip) as opposed to a bug. `MasterNotFoundError` (Sentinel mid-
# failover) subclasses ConnectionError. A READONLY reply (talking to a
# demoted master in standalone mode) is the same situation.
REDIS_UNAVAILABLE_ERRORS = (
    redis_exceptions.ConnectionError,
    redis_exceptions.TimeoutError,
    redis_exceptions.ReadOnlyError,
    TimeoutError,
)


class AuthBackendUnavailable(Exception):
    """Redis is unreachable and there is no usable stale answer for this key.
    app/core/auth.py turns it into a clean 503 + Retry-After."""


_TEAM_IDS_KEY = "team_config:__index__"
_CONFIG_CHANGE_CHANNEL = "gateway:config:changed"


def _team_key(team_id: str) -> str:
    return f"team_config:{team_id}"


def _key_index_key(api_key_hash: str) -> str:
    return f"team_key_index:{api_key_hash}"


class TeamConfigStore:
    CACHE_TTL_SECONDS = 2.0
    CONFIG_CHANGE_CHANNEL = _CONFIG_CHANGE_CHANNEL

    def __init__(self, redis: Redis, *, stale_if_error_seconds: float = 0.0) -> None:
        self._redis = redis
        self._cache: dict[str, tuple[float, TeamConfig]] = {}
        # Phase 10b stale-if-error (see team_by_api_key_hash). Deliberately
        # separate from `_cache`: invalidate() must not erase the only copy
        # we could still serve while Redis is down. Bounded by the number of
        # real keys/teams -- unknown keys are never stored.
        self._stale_window = stale_if_error_seconds
        self._stale_keys: dict[str, tuple[float, str]] = {}  # key hash -> (last verified, team_id)
        self._stale_teams: dict[str, TeamConfig] = {}
        self._stale_counter = None
        self._last_stale_log = float("-inf")

    def bind_metrics(self, metrics) -> None:
        self._stale_counter = (
            None if metrics is None else metrics.config_stale_served_total.labels(store="auth")
        )

    # -- seeding ---------------------------------------------------------

    async def seed_from_yaml_if_empty(self, gateway_config: GatewayConfig) -> int:
        """Idempotent: writes nothing (returns 0) if any team already exists."""
        existing = await self._redis.scard(_TEAM_IDS_KEY)
        if existing:
            logger.info("team_config already present in Redis (%d teams) — skipping seed", existing)
            return 0
        for team in gateway_config.teams.values():
            await self._write_team(team)
        logger.info("seeded %d teams from teams.yaml into Redis", len(gateway_config.teams))
        return len(gateway_config.teams)

    async def _write_team(self, team: TeamConfig) -> None:
        key = _team_key(team.team_id)
        pipe = self._redis.pipeline(transaction=True)
        pipe.hset(
            key,
            mapping={
                "team_id": team.team_id,
                "api_key_hash": team.api_key_hash,
                "allowed_models": json.dumps(team.allowed_models),
                "rpm_cap": team.rpm_cap,
                "tpm_cap": team.tpm_cap,
                "budget_cap_usd": team.budget_cap_usd,
                "budget_period": team.budget_period,
                "priority_tier": team.priority_tier,
                "policy": team.policy.model_dump_json(),
                "org_id": team.org_id,
                # Phase 9b: persisted as an explicit "1"/"0" string rather
                # than relying on Redis's own (nonexistent) bool type —
                # see module docstring.
                "semantic_cache_enabled": "1" if team.semantic_cache_enabled else "0",
                # Phase 11b: same explicit-string persistence; "" = use default rate.
                "eval_enabled": "1" if team.eval_enabled else "0",
                "eval_sample_rate": "" if team.eval_sample_rate is None else repr(team.eval_sample_rate),
                # Phase 12a: explicit-string persistence again; absent on older teams -> off.
                "shadow_enabled": "1" if team.shadow_enabled else "0",
            },
        )
        pipe.sadd(_TEAM_IDS_KEY, team.team_id)
        pipe.set(_key_index_key(team.api_key_hash), team.team_id)
        await pipe.execute()

    @staticmethod
    def _deserialize(raw: dict) -> TeamConfig:
        return TeamConfig(
            team_id=raw["team_id"],
            api_key_hash=raw["api_key_hash"],
            allowed_models=json.loads(raw.get("allowed_models") or "[]"),
            rpm_cap=int(raw.get("rpm_cap", 60)),
            tpm_cap=int(raw.get("tpm_cap", 100_000)),
            budget_cap_usd=float(raw.get("budget_cap_usd", 50.0)),
            budget_period=raw.get("budget_period", "monthly"),
            priority_tier=raw.get("priority_tier", "realtime"),
            policy=TeamPolicy.model_validate_json(raw.get("policy") or "{}"),
            # Phase 8: absent for any team written to Redis before Phase 8
            # shipped — falls back to TeamConfig's own DEFAULT_ORG_ID
            # default via config.py's import, kept local here to avoid a
            # second import just for the one constant.
            org_id=raw.get("org_id") or "default-org",
            # Phase 9b: same backward-compat shape as org_id above — a
            # team written before this phase shipped has no such field at
            # all, and must read back as caching-off, not raise.
            semantic_cache_enabled=raw.get("semantic_cache_enabled", "0") == "1",
            # Phase 11b: absent on teams written before this phase -> off.
            eval_enabled=raw.get("eval_enabled", "0") == "1",
            eval_sample_rate=float(raw["eval_sample_rate"]) if raw.get("eval_sample_rate") else None,
            shadow_enabled=raw.get("shadow_enabled", "0") == "1",
        )

    # -- reads -------------------------------------------------------------

    async def get_team(self, team_id: str, *, use_cache: bool = True) -> TeamConfig | None:
        if use_cache:
            cached = self._cache.get(team_id)
            if cached is not None and (time.monotonic() - cached[0]) < self.CACHE_TTL_SECONDS:
                return cached[1]

        raw = await self._redis.hgetall(_team_key(team_id))
        if not raw:
            self._cache.pop(team_id, None)
            self._stale_teams.pop(team_id, None)
            return None

        team = self._deserialize(raw)
        self._cache[team_id] = (time.monotonic(), team)
        self._stale_teams[team_id] = team
        return team

    async def team_by_api_key_hash(self, api_key_hash: str) -> TeamConfig | None:
        """Resolve a key hash to its team.

        Stale-if-error (Phase 10b, decision recorded in the 10b guide): while
        Redis answers, this is exactly as before -- a revoked or unknown key
        is rejected immediately and the remembered copy is dropped. Only when
        Redis is UNREACHABLE do we serve the team last verified for this very
        key, and only within `stale_if_error_seconds` of that verification;
        otherwise AuthBackendUnavailable (-> 503). So a revoked key can
        outlive its revocation only during a Redis outage, and only for the
        bounded window.
        """
        try:
            team_id = await self._redis.get(_key_index_key(api_key_hash))
            if not team_id:
                self._stale_keys.pop(api_key_hash, None)
                return None
            self._stale_keys[api_key_hash] = (time.monotonic(), team_id)
            return await self.get_team(team_id)
        except REDIS_UNAVAILABLE_ERRORS as exc:
            return self._serve_stale(api_key_hash, exc)

    def _serve_stale(self, api_key_hash: str, exc: BaseException) -> TeamConfig:
        entry = self._stale_keys.get(api_key_hash)
        if self._stale_window > 0 and entry is not None:
            verified_at, team_id = entry
            team = self._stale_teams.get(team_id)
            if team is not None and time.monotonic() - verified_at <= self._stale_window:
                if self._stale_counter is not None:
                    self._stale_counter.inc()
                now = time.monotonic()
                if now - self._last_stale_log >= 30.0:  # once per outage burst, not per request
                    self._last_stale_log = now
                    logger.warning(
                        "Redis unavailable (%s): serving team %r from stale auth cache",
                        type(exc).__name__,
                        team_id,
                    )
                return team
        raise AuthBackendUnavailable("Redis is unavailable and no recent verification exists") from exc

    async def all_team_ids(self) -> list[str]:
        members = await self._redis.smembers(_TEAM_IDS_KEY)
        return sorted(members)

    # -- writes (Admin API) ------------------------------------------------

    async def update_team(self, team_id: str, patch: dict) -> TeamConfig:
        """
        Partial update. Raises KeyError if the team doesn't exist — the
        Admin API turns that into a 404, never silently creates a team via
        PATCH (team provisioning is a distinct, deliberately out-of-scope-
        for-Phase-2 operation; see README "What's still stubbed").
        """
        current = await self.get_team(team_id, use_cache=False)
        if current is None:
            raise KeyError(team_id)

        updated = current.model_copy(update=patch)
        await self._write_team(updated)
        self.invalidate(team_id)

        try:
            await self._redis.publish(self.CONFIG_CHANGE_CHANNEL, team_id)
        except Exception:  # pragma: no cover - defensive, publish is best-effort
            logger.warning("failed to publish config-change event for %s", team_id, exc_info=True)

        return updated

    def invalidate(self, team_id: str | None = None) -> None:
        if team_id is None:
            self._cache.clear()
        else:
            self._cache.pop(team_id, None)
