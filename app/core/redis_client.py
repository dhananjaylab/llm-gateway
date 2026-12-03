"""
Async Redis client construction.

One place that decides connection parameters, so app/main.py's lifespan
and any script (scripts/seed_teams.py) build a client the same way.
`decode_responses=True` matters: every consumer in this codebase (Lua
script args/returns, HGETALL results, pub/sub messages) works with `str`,
not `bytes` — flipping this flag would break `team_store.py`'s
`hgetall()` parsing silently.

Phase 10b adds Sentinel support behind the same seam. Every consumer still
receives an ordinary `redis.asyncio.Redis`; in sentinel mode it is the
client `Sentinel.master_for()` returns, whose connection pool re-asks the
Sentinels for the master address on every (re)connect. That is why Lua
scripts, pub/sub, `HEXPIRE` and vector sets need no change, and why the key
schema is untouched. `build_redis_client` keeps its pre-10b signature for
the scripts that call it.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.asyncio.connection import ConnectionPool
from redis.asyncio.retry import Retry
from redis.asyncio.sentinel import Sentinel
from redis.backoff import ExponentialWithJitterBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError


def build_redis_client(
    redis_url: str,
    socket_timeout: float = 5.0,
    socket_connect_timeout: float = 5.0,
    max_connections: int = 50,
) -> Redis:
    # Use explicit connection pool for better control over resource limits
    pool = ConnectionPool.from_url(
        redis_url,
        decode_responses=True,
        socket_connect_timeout=socket_connect_timeout,
        socket_timeout=socket_timeout,
        health_check_interval=30,
        max_connections=max_connections,
        retry_on_timeout=True,
    )
    return Redis(connection_pool=pool)


def parse_sentinel_hosts(raw: str) -> list[tuple[str, int]]:
    """'a:26379, b:26379' -> [('a', 26379), ('b', 26379)]. Raises ValueError
    with the offending token, so a typo fails at startup with a clear message."""
    hosts: list[tuple[str, int]] = []
    for token in (t.strip() for t in raw.split(",")):
        if not token:
            continue
        host, sep, port = token.rpartition(":")
        if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536:
            raise ValueError(f"invalid sentinel address {token!r}; expected host:port")
        hosts.append((host, int(port)))
    if not hosts:
        raise ValueError("no sentinel addresses given")
    return hosts


@dataclass
class RedisConnection:
    """A client plus whatever must be closed/consulted alongside it."""

    client: Redis
    sentinel: Sentinel | None = None
    master_name: str | None = None

    @property
    def mode(self) -> str:
        return "sentinel" if self.sentinel is not None else "standalone"

    async def discover_master(self) -> tuple[str, int]:
        """Current master address according to the Sentinels (sentinel mode only)."""
        assert self.sentinel is not None and self.master_name is not None
        host, port = await self.sentinel.discover_master(self.master_name)
        return str(host), int(port)

    async def aclose(self) -> None:
        await self.client.aclose()
        if self.sentinel is not None:
            # The Sentinel object owns one small client per sentinel node.
            for node in self.sentinel.sentinels:
                with contextlib.suppress(Exception):
                    await node.aclose()


def _retry_for(attempts: int | None) -> Retry | None:
    if attempts is None:
        return None  # keep redis-py's default policy
    # Bounded: total sleep across all attempts stays well under a second.
    return Retry(
        ExponentialWithJitterBackoff(cap=0.25, base=0.02),
        attempts,
        supported_errors=(RedisConnectionError, RedisTimeoutError),
    )


def build_redis_connection(settings) -> RedisConnection:
    """Build the client for `settings.redis_mode`. Standalone is exactly the
    pre-10b client; sentinel mode returns the master-following client."""
    if settings.redis_mode != "sentinel":
        client = build_redis_client(
            settings.redis_url,
            socket_timeout=settings.redis_socket_timeout_seconds,
            socket_connect_timeout=settings.redis_socket_connect_timeout_seconds,
            max_connections=settings.redis_max_connections,
        )
        return RedisConnection(client=client)

    hosts = parse_sentinel_hosts(settings.redis_sentinels)
    timeouts = {
        "socket_timeout": settings.redis_socket_timeout_seconds,
        "socket_connect_timeout": settings.redis_socket_connect_timeout_seconds,
    }
    # Sentinel auth is separate from data-node auth: never send the data
    # password to a sentinel or vice versa.
    sentinel_kwargs = dict(timeouts)
    if settings.redis_sentinel_password:
        sentinel_kwargs["password"] = settings.redis_sentinel_password

    data_kwargs: dict = {
        "decode_responses": True,
        "health_check_interval": 30,
        "max_connections": settings.redis_max_connections,
        "db": settings.redis_db,
        **timeouts,
    }
    if settings.redis_password:
        data_kwargs["password"] = settings.redis_password
    retry = _retry_for(settings.redis_retry_attempts)
    if retry is not None:
        data_kwargs["retry"] = retry
    else:
        data_kwargs["retry_on_timeout"] = True

    sentinel = Sentinel(hosts, sentinel_kwargs=sentinel_kwargs, **data_kwargs)
    client = sentinel.master_for(settings.redis_sentinel_master_name)
    return RedisConnection(client=client, sentinel=sentinel, master_name=settings.redis_sentinel_master_name)
