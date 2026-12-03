"""
Redis master-change watcher (Phase 10b, docs/PHASE10_KICKOFF_SCOPING.md 10b).

Redis Sentinel promotes a replica when the master dies; the gateway's client
follows automatically (its pool re-asks the Sentinels on reconnect), so no
request path needs to know a failover happened. This watcher exists so that
OPERATORS know: it polls the Sentinels for the current master address and,
when it changes, counts a failover (`gen_ai_redis_failovers_total`) and logs
old -> new. The `RedisMasterChanged` alert is built on that counter.

Deliberately tolerant: a failed discovery (all Sentinels briefly
unreachable, or no master elected yet -- exactly what a failover looks like)
is NOT a change and keeps the last known address; the next successful poll
that sees a different address is the failover. The first successful poll
only establishes the baseline. A master that restarts in place on the same
address is not a failover for this purpose.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

logger = logging.getLogger("gateway.lifecycle.redis_topology")

Address = tuple[str, int]


@dataclass
class TopologyStatus:
    master: Address | None = None
    failovers: int = 0
    last_error: str | None = None


async def watch_master(
    *,
    discover: Callable[[], Awaitable[Address]],
    interval_seconds: float,
    status: TopologyStatus,
    metrics=None,
) -> None:
    """Runs until cancelled. Never raises except CancelledError."""
    while True:
        try:
            address = await discover()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # discovery failure is data, not a crash
            msg = f"{type(exc).__name__}: {exc}"
            if msg != status.last_error:  # log each distinct failure once, not every poll
                logger.warning("redis master discovery failed: %s", msg)
            status.last_error = msg
        else:
            status.last_error = None
            if status.master is None:
                logger.info("redis master is %s:%s", *address)
            elif address != status.master:
                status.failovers += 1
                logger.warning("redis master changed (failover): %s:%s -> %s:%s", *status.master, *address)
                if metrics is not None:
                    metrics.redis_failovers_total.inc()
            status.master = address
        await asyncio.sleep(interval_seconds)
