"""
test_listener_supervision.py

Phase 10a, docs/PHASE10_KICKOFF_SCOPING.md Sec 3 F1: before this phase, a
dropped pub/sub connection silently killed a config-reload listener for the
life of the process. These tests inject exactly that failure and assert the
listener comes back, re-syncs, and keeps serving events.

The first three tests were written BEFORE the fix and run against the old
app/main.py to prove the bug was real (they failed: the listener task died
on the first connection error and no event after the drop was ever
delivered). They are the regression guard for it.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import fakeredis
import pytest
from redis import exceptions as redis_exceptions

from app.lifecycle.supervisor import ListenerStatus, backoff_delay, supervise_pubsub
from app.main import _listen_for_full_refresh, _listen_for_store_changes
from app.observability.metrics import build_metrics

CHANNEL = "gateway:test:changed"
FAST = {"backoff_base_seconds": 0.01, "backoff_max_seconds": 0.02}


class _DroppingPubSub:
    """A pub/sub whose connection dies right after subscribing."""

    async def subscribe(self, *_a):
        return None

    async def listen(self):
        raise redis_exceptions.ConnectionError("connection dropped")
        yield  # pragma: no cover - makes this an async generator

    async def unsubscribe(self, *_a):
        raise redis_exceptions.ConnectionError("already gone")  # cleanup must tolerate this

    async def aclose(self):
        return None


class _EndingPubSub(_DroppingPubSub):
    """listen() simply ends (connection closed cleanly) instead of raising."""

    async def listen(self):
        return
        yield  # pragma: no cover


class _FlakyRedis:
    """First `pubsub()` returns a doomed one; every later call is real."""

    def __init__(self, real, first=None):
        self._real = real
        self._first = first if first is not None else _DroppingPubSub()
        self.pubsub_calls = 0

    def pubsub(self):
        self.pubsub_calls += 1
        if self.pubsub_calls == 1:
            return self._first
        return self._real.pubsub()


@pytest.fixture
def real_redis():
    return fakeredis.FakeAsyncRedis(decode_responses=True, version=(8, 0, 0))


async def _until(predicate, *, timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if await predicate():
            return True
        await asyncio.sleep(0.01)
    return False


async def _subscribed(real_redis) -> bool:
    return any(n >= 1 for _ch, n in await real_redis.pubsub_numsub(CHANNEL))


def _app(redis, metrics=None):
    return SimpleNamespace(state=SimpleNamespace(redis=redis, metrics=metrics))


async def test_full_refresh_listener_recovers_after_connection_drop(real_redis):
    calls: list[int] = []

    async def refresh():
        calls.append(1)

    app = _app(_FlakyRedis(real_redis))
    task = asyncio.create_task(_listen_for_full_refresh(app, channel=CHANNEL, refresh_fn=refresh, **FAST))
    try:
        assert await _until(lambda: _subscribed(real_redis)), "listener never re-subscribed after the drop"
        # Re-sync on reconnect: a missed event must not leave stale state.
        assert await _until(lambda: _async(len(calls) >= 1))
        before = len(calls)
        await real_redis.publish(CHANNEL, "pricing-changed")
        assert await _until(lambda: _async(len(calls) > before)), "event after the drop was never delivered"
        assert not task.done()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_store_listener_recovers_and_invalidates_everything_on_reconnect(real_redis):
    seen: list[object] = []
    app = _app(_FlakyRedis(real_redis))
    task = asyncio.create_task(
        _listen_for_store_changes(app, channel=CHANNEL, invalidate=seen.append, **FAST)
    )
    try:
        assert await _until(lambda: _subscribed(real_redis))
        # `invalidate(None)` == clear the whole cache (TeamConfigStore/OrgConfigStore contract).
        assert await _until(lambda: _async(None in seen))
        await real_redis.publish(CHANNEL, "team-a")
        assert await _until(lambda: _async("team-a" in seen)), "targeted invalidation lost after the drop"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_listener_reconnects_when_listen_ends_without_an_error(real_redis):
    calls: list[int] = []

    async def refresh():
        calls.append(1)

    app = _app(_FlakyRedis(real_redis, first=_EndingPubSub()))
    task = asyncio.create_task(_listen_for_full_refresh(app, channel=CHANNEL, refresh_fn=refresh, **FAST))
    try:
        assert await _until(lambda: _subscribed(real_redis))
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_a_failing_handler_does_not_tear_down_the_subscription(real_redis):
    seen: list[str] = []

    def handler(data):
        seen.append(data)
        if data == "boom":
            raise RuntimeError("bad refresh")

    status = ListenerStatus(channel=CHANNEL)
    task = asyncio.create_task(
        supervise_pubsub(
            get_redis=lambda: real_redis,
            channel=CHANNEL,
            on_message=handler,
            on_subscribed=lambda: None,
            status=status,
            **FAST,
        )
    )
    try:
        assert await _until(lambda: _subscribed(real_redis))
        await real_redis.publish(CHANNEL, "boom")
        await real_redis.publish(CHANNEL, "after")
        assert await _until(lambda: _async("after" in seen)), "listener died after a handler error"
        assert status.reconnects == 0  # a handler error is NOT a reconnect
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_first_subscribe_does_not_run_the_resync_but_a_resubscribe_does(real_redis):
    resyncs: list[int] = []
    status = ListenerStatus(channel=CHANNEL)
    task = asyncio.create_task(
        supervise_pubsub(
            get_redis=lambda: real_redis,
            channel=CHANNEL,
            on_message=lambda _d: None,
            on_subscribed=lambda: resyncs.append(1),
            status=status,
            **FAST,
        )
    )
    try:
        assert await _until(lambda: _subscribed(real_redis))
        await asyncio.sleep(0.05)
        assert resyncs == [], "healthy boot path must not trigger an extra refresh"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_status_and_metrics_track_disconnects_and_reconnects(real_redis):
    metrics = build_metrics()
    app = _app(_FlakyRedis(real_redis), metrics=metrics)
    task = asyncio.create_task(
        _listen_for_full_refresh(app, channel=CHANNEL, refresh_fn=lambda: _async(None), **FAST)
    )
    try:
        assert await _until(lambda: _subscribed(real_redis))
        assert await _until(
            lambda: _async(metrics.config_listener_connected.labels(channel=CHANNEL)._value.get() == 1)
        )
        assert app.state.listener_status[CHANNEL].reconnects == 1
        assert metrics.config_listener_reconnects_total.labels(channel=CHANNEL)._value.get() == 1
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert metrics.config_listener_connected.labels(channel=CHANNEL)._value.get() == 0


async def test_cancellation_still_stops_the_listener_promptly(real_redis):
    status = ListenerStatus(channel=CHANNEL)
    task = asyncio.create_task(
        supervise_pubsub(
            get_redis=lambda: real_redis,
            channel=CHANNEL,
            on_message=lambda _d: None,
            on_subscribed=lambda: None,
            status=status,
            **FAST,
        )
    )
    assert await _until(lambda: _subscribed(real_redis))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1.0)
    assert status.connected is False


def test_backoff_is_capped_exponential_with_jitter():
    for attempt in range(12):
        delay = backoff_delay(attempt, base=0.5, cap=30.0)
        ceiling = min(30.0, 0.5 * 2**attempt)
        assert ceiling * 0.5 <= delay <= ceiling
    # Fully capped from attempt 6 on (0.5 * 64 > 30).
    assert all(backoff_delay(10, base=0.5, cap=30.0) >= 15.0 for _ in range(50))
    # Jitter: not every delay is identical.
    assert len({backoff_delay(3, base=0.5, cap=30.0) for _ in range(20)}) > 1


async def _async(value):
    return value
