"""
Console sessions in Redis.

The browser holds a random 256-bit token in a cookie. Redis holds the record under the token's SHA-256,
so a copy of the database does not contain usable cookies. A session ends after `idle_seconds` without
use, and after `max_seconds` whatever happens.

Anyone who can write to Redis can create a session. Redis already holds the gateway's configuration and
key hashes and has to be protected as such.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field

from redis.asyncio import Redis

_PREFIX = "console:session:"
_LOCK_PREFIX = "console:session-check:"
_LOCK_SECONDS = 30
_RETRY_SECONDS = 10  # after a check that failed


@dataclass
class Session:
    sub: str
    name: str
    role: str
    teams: list[str] = field(default_factory=list)
    created_at: float = 0.0
    checked_at: float = 0.0  # last time the provider confirmed this sign-in
    refresh_token: str = ""


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class SessionStore:
    def __init__(
        self,
        redis: Redis,
        *,
        idle_seconds: int,
        max_seconds: int,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._redis = redis
        self.idle_seconds = idle_seconds
        self.max_seconds = max_seconds
        self.clock = clock

    def expires_at(self, session: Session) -> float:
        return session.created_at + self.max_seconds

    def _ttl(self, session: Session) -> int:
        return max(0, int(min(self.idle_seconds, self.expires_at(session) - self.clock())))

    async def create(self, session: Session) -> str:
        token = secrets.token_urlsafe(32)
        session.created_at = session.checked_at = self.clock()
        await self._redis.set(_PREFIX + _digest(token), json.dumps(asdict(session)), ex=self._ttl(session))
        return token

    async def load(self, token: str) -> Session | None:
        raw = await self._redis.get(_PREFIX + _digest(token))
        if raw is None:
            return None
        session = Session(**json.loads(raw))
        if self.clock() >= self.expires_at(session):
            await self.delete(token)
            return None
        return session

    async def touch(self, token: str, session: Session) -> None:
        """Push the idle deadline out. EXPIRE cannot bring back a session that was signed out."""
        ttl = self._ttl(session)
        if ttl > 0:
            await self._redis.expire(_PREFIX + _digest(token), ttl)

    async def save(self, token: str, session: Session) -> None:
        # xx: never recreate a session that a sign-out removed while we were talking to the provider.
        await self._redis.set(_PREFIX + _digest(token), json.dumps(asdict(session)), keepttl=True, xx=True)

    async def delete(self, token: str) -> None:
        await self._redis.delete(_PREFIX + _digest(token))

    async def lock_check(self, token: str) -> bool:
        """One request at a time re-checks a session with the provider."""
        return bool(await self._redis.set(_LOCK_PREFIX + _digest(token), "1", nx=True, ex=_LOCK_SECONDS))

    async def delay_check(self, token: str) -> None:
        await self._redis.expire(_LOCK_PREFIX + _digest(token), _RETRY_SECONDS)

    async def unlock_check(self, token: str) -> None:
        await self._redis.delete(_LOCK_PREFIX + _digest(token))
