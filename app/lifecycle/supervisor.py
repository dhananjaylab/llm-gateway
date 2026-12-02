"""
Supervised pub/sub listener (Phase 10a, docs/PHASE10_KICKOFF_SCOPING.md Sec 3 F1 / Sec 4).

Why this exists: before Phase 10a, the four config-reload listeners in
app/main.py each caught only `asyncio.CancelledError`. If the pub/sub
connection dropped (Redis restart, failover, network blip), `listen()`
raised, the task died, and nothing ever restarted it. `TeamConfigStore` and
`OrgConfigStore` self-heal through a 2 s cache TTL, but `TiersConfigStore`
and `PricingStore` keep the whole table resident and refresh ONLY on a
pub/sub event or at startup -- so after one Redis blip an instance could
serve stale tiers/pricing for the rest of its life.

What this does, per channel:

1. subscribe, then -- on every RE-subscribe, not the first -- run
   `on_subscribed()`, a full refresh/invalidate. That is what closes the gap:
   an event published while the listener was down is never lost, because the
   full refresh re-reads the source of truth instead of replaying missed
   events. The first subscribe is skipped on purpose: lifespan startup has
   just refreshed these stores, and running another refresh in the
   background would change the healthy boot path (it overwrote a test's
   direct edit of the live pricing table, caught by
   test_fallback_chain.py). Residual, pre-existing and unchanged: an event
   published in the few milliseconds between startup's refresh and the first
   subscribe is not replayed.
2. dispatch each message to `on_message`. A handler that raises is logged and
   the subscription continues -- one bad refresh must not tear down the
   listener.
3. on ANY connection-level failure (or a `listen()` that simply ends), mark
   the channel disconnected, back off (capped exponential with jitter so a
   whole fleet doesn't reconnect in lock-step after a failover) and go
   around again. `CancelledError` always propagates -- shutdown still works.

Status is exposed on `ListenerStatus` (and, when metrics are enabled, as the
`gateway_config_listener_connected` gauge / reconnect counter) so a listener
that cannot recover is an alert, not a silent staleness bug.

Note for callers: `on_subscribed` for the full-table stores is
`store.refresh()`, which mutates its table IN PLACE (see PricingStore /
TiersConfigStore docstrings) -- this module only ever calls it, never
replaces or reassigns the table, so that RCU contract is preserved.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

logger = logging.getLogger("gateway.lifecycle.supervisor")

DEFAULT_BACKOFF_BASE_SECONDS = 0.5
DEFAULT_BACKOFF_MAX_SECONDS = 30.0


@dataclass
class ListenerStatus:
    channel: str
    connected: bool = False
    reconnects: int = 0
    last_error: str | None = None


def backoff_delay(attempt: int, *, base: float, cap: float) -> float:
    """Capped exponential backoff with "equal jitter": half the delay is
    fixed, half random, so the delay is never ~0 (which would hammer a
    recovering Redis) and never identical across instances."""
    delay = min(cap, base * (2**attempt))
    return delay * (0.5 + random.random() / 2)


async def _maybe_await(value) -> None:
    if inspect.isawaitable(value):
        await value


def _set_connected(status: ListenerStatus, metrics, connected: bool) -> None:
    status.connected = connected
    if metrics is not None:
        metrics.config_listener_connected.labels(channel=status.channel).set(1 if connected else 0)


async def supervise_pubsub(
    *,
    get_redis: Callable[[], object],
    channel: str,
    on_message: Callable[[object], Awaitable[None] | None],
    on_subscribed: Callable[[], Awaitable[None] | None],
    status: ListenerStatus,
    metrics=None,
    backoff_base_seconds: float = DEFAULT_BACKOFF_BASE_SECONDS,
    backoff_max_seconds: float = DEFAULT_BACKOFF_MAX_SECONDS,
) -> None:
    attempt = 0
    first_pass = True
    while True:
        pubsub = None
        try:
            pubsub = get_redis().pubsub()
            await pubsub.subscribe(channel)
            if not first_pass:
                await _maybe_await(on_subscribed())
            _set_connected(status, metrics, True)
            status.last_error = None
            attempt = 0
            async for message in pubsub.listen():
                if message.get("type") != "message":
                    continue
                try:
                    await _maybe_await(on_message(message["data"]))
                except Exception:
                    logger.warning(
                        "config listener %s: handler failed, keeping subscription", channel, exc_info=True
                    )
            # listen() returned without raising: the connection was closed
            # cleanly under us. Same recovery path as an error.
            status.last_error = "listen() ended"
            logger.warning("config listener %s: subscription ended, reconnecting", channel)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            status.last_error = f"{type(exc).__name__}: {exc}"
            logger.warning("config listener %s: connection lost (%s), reconnecting", channel, exc)
        finally:
            _set_connected(status, metrics, False)
            if pubsub is not None:
                with contextlib.suppress(Exception):
                    await pubsub.unsubscribe(channel)
                with contextlib.suppress(Exception):
                    await pubsub.aclose()

        first_pass = False
        status.reconnects += 1
        if metrics is not None:
            metrics.config_listener_reconnects_total.labels(channel=channel).inc()
        await asyncio.sleep(backoff_delay(attempt, base=backoff_base_seconds, cap=backoff_max_seconds))
        attempt += 1
