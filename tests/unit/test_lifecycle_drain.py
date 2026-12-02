"""
test_lifecycle_drain.py

Phase 10a graceful drain (docs/PHASE10_KICKOFF_SCOPING.md Sec 4, D3): the
in-flight accounting, the 503-while-draining contract, the clean abort of
whatever is still running at the deadline (a stream ends with a well-formed
SSE error frame, not a torn socket), SIGTERM chaining, and the health
endpoint matrix on the real app.
"""

from __future__ import annotations

import asyncio
import json
import signal

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.applications import Starlette
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from app.lifecycle.drain import DrainState, LifecycleMiddleware, install_sigterm_drain
from app.observability.metrics import build_metrics

from .conftest import DATA_SCIENCE_KEY, running_app_client

# -- a tiny app wrapped by the real middleware ----------------------------


def _make_app(drain: DrainState, gate: asyncio.Event | None = None):
    async def quick(_request):
        return JSONResponse({"ok": True})

    async def slow(_request):
        if gate is not None:
            await gate.wait()
        return JSONResponse({"done": True})

    async def hang_before_response(_request):
        await asyncio.sleep(30)
        return JSONResponse({"never": True})

    async def boom(_request):
        raise RuntimeError("handler exploded")

    async def stream(_request):
        async def gen():
            yield b"data: one\n\n"
            yield b"data: two\n\n"
            await asyncio.sleep(30)  # a stream that outlives the drain deadline
            yield b"data: never\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    async def livez(_request):
        return JSONResponse({"status": "alive"})

    app = Starlette(
        routes=[
            Route("/quick", quick),
            Route("/slow", slow),
            Route("/hang", hang_before_response),
            Route("/boom", boom),
            Route("/stream", stream),
            Route("/livez", livez),
        ]
    )
    return LifecycleMiddleware(app, drain)


def _client(asgi_app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=asgi_app, raise_app_exceptions=False), base_url="http://t")


async def _until(predicate, timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return False


# -- accounting ----------------------------------------------------------


async def test_in_flight_is_counted_and_returns_to_zero():
    drain = DrainState()
    gate = asyncio.Event()
    async with _client(_make_app(drain, gate)) as client:
        task = asyncio.create_task(client.get("/slow"))
        assert await _until(lambda: drain.in_flight == 1)
        gate.set()
        assert (await task).status_code == 200
    assert drain.in_flight == 0
    assert await drain.wait_idle(0.1) is True


async def test_in_flight_returns_to_zero_when_the_handler_raises():
    drain = DrainState()
    async with _client(_make_app(drain)) as client:
        resp = await client.get("/boom")
    assert resp.status_code == 500
    assert drain.in_flight == 0


async def test_wait_idle_times_out_while_a_request_is_running():
    drain = DrainState()
    gate = asyncio.Event()
    async with _client(_make_app(drain, gate)) as client:
        task = asyncio.create_task(client.get("/slow"))
        assert await _until(lambda: drain.in_flight == 1)
        assert await drain.wait_idle(0.05) is False
        gate.set()
        await task


async def test_gauges_follow_state():
    drain = DrainState()
    metrics = build_metrics()
    drain.bind_metrics(metrics)
    gate = asyncio.Event()
    async with _client(_make_app(drain, gate)) as client:
        task = asyncio.create_task(client.get("/slow"))
        assert await _until(lambda: drain.in_flight == 1)
        assert metrics.in_flight_requests._value.get() == 1
        assert metrics.draining._value.get() == 0
        drain.begin_drain()
        assert metrics.draining._value.get() == 1
        gate.set()
        await task
    assert metrics.in_flight_requests._value.get() == 0


# -- draining contract ---------------------------------------------------


async def test_new_requests_get_503_with_retry_headers_while_draining():
    drain = DrainState()
    drain.begin_drain()
    async with _client(_make_app(drain)) as client:
        resp = await client.get("/quick")
    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "1"
    assert resp.headers["connection"] == "close"
    assert resp.json()["error"]["type"] == "service_draining"
    assert drain.in_flight == 0  # a refused request is never counted


async def test_health_paths_keep_answering_and_are_not_counted_while_draining():
    drain = DrainState()
    drain.begin_drain()
    async with _client(_make_app(drain)) as client:
        resp = await client.get("/livez")
    assert resp.status_code == 200
    assert drain.in_flight == 0


async def test_an_in_flight_request_finishes_normally_during_drain():
    drain = DrainState()
    gate = asyncio.Event()
    async with _client(_make_app(drain, gate)) as client:
        task = asyncio.create_task(client.get("/slow"))
        assert await _until(lambda: drain.in_flight == 1)
        drain.begin_drain(timeout_seconds=5)  # deadline far away
        gate.set()
        resp = await task
    assert resp.status_code == 200
    assert resp.json() == {"done": True}
    assert drain.aborted_total == 0


async def test_begin_drain_is_idempotent():
    drain = DrainState()
    drain.begin_drain(timeout_seconds=5)
    handle = drain._abort_handle
    drain.begin_drain(timeout_seconds=1)
    assert drain._abort_handle is handle
    handle.cancel()


# -- the deadline: a clean ending, not a torn socket ---------------------


async def test_stream_still_open_at_the_deadline_ends_with_a_clean_sse_error_frame():
    drain = DrainState()
    async with _client(_make_app(drain)) as client:
        task = asyncio.create_task(client.get("/stream"))
        assert await _until(lambda: drain.in_flight == 1)
        await asyncio.sleep(0.05)  # let the first frames flow
        drain.begin_drain(timeout_seconds=0.1)
        resp = await asyncio.wait_for(task, 2.0)

    assert resp.status_code == 200
    body = resp.text
    assert "data: one" in body and "data: two" in body  # what was already sent is kept
    assert "data: never" not in body
    assert body.rstrip().endswith("}")  # the last frame is the complete error frame
    frame = body[body.index("event: error") :]
    assert frame.startswith("event: error\ndata: ")
    payload = json.loads(frame.split("data: ", 1)[1].strip())
    assert payload["error"]["type"] == "gateway_shutting_down"
    assert drain.aborted_total == 1
    assert drain.in_flight == 0


async def test_request_that_never_started_responding_gets_a_503_at_the_deadline():
    drain = DrainState()
    async with _client(_make_app(drain)) as client:
        task = asyncio.create_task(client.get("/hang"))
        assert await _until(lambda: drain.in_flight == 1)
        drain.begin_drain(timeout_seconds=0.1)
        resp = await asyncio.wait_for(task, 2.0)
    assert resp.status_code == 503
    assert resp.json()["error"]["type"] == "service_draining"
    assert drain.in_flight == 0


async def test_cancellation_not_caused_by_the_drain_still_propagates():
    """The middleware may only absorb cancellations IT requested. A server
    cancelling the request task for any other reason must still unwind."""
    drain = DrainState()
    gate = asyncio.Event()
    async with _client(_make_app(drain, gate)) as client:
        task = asyncio.create_task(client.get("/slow"))
        assert await _until(lambda: drain.in_flight == 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert drain.in_flight == 0


# -- SIGTERM chaining ----------------------------------------------------


async def test_sigterm_triggers_drain_and_still_calls_the_previous_handler():
    original = signal.getsignal(signal.SIGTERM)
    previous_calls: list[int] = []
    signal.signal(signal.SIGTERM, lambda signum, frame: previous_calls.append(signum))
    drain = DrainState()
    restore = install_sigterm_drain(drain, loop=asyncio.get_running_loop(), timeout_seconds=30)
    try:
        signal.raise_signal(signal.SIGTERM)
        await asyncio.sleep(0.05)  # let call_soon_threadsafe run
        assert drain.draining is True
        assert previous_calls == [signal.SIGTERM]  # uvicorn's handler still runs
    finally:
        restore()
        if drain._abort_handle is not None:
            drain._abort_handle.cancel()
        restored = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, original)
    assert callable(restored) and restored is not None


async def test_sigterm_handler_is_not_installed_over_the_default_action():
    """Installing over SIG_DFL would swallow SIGTERM and the process would
    never exit -- must be a no-op instead."""
    original = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    try:
        restore = install_sigterm_drain(DrainState(), loop=asyncio.get_running_loop(), timeout_seconds=30)
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
        restore()
    finally:
        signal.signal(signal.SIGTERM, original)


# -- health endpoints on the real app ------------------------------------


async def test_health_matrix_before_startup_running_and_draining(app, fake_redis):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://t") as bare:
        # Lifespan has NOT run: alive, but not started and not ready.
        assert (await bare.get("/livez")).status_code == 200
        assert (await bare.get("/healthz")).status_code == 200
        startup = await bare.get("/startupz")
        assert startup.status_code == 503 and startup.json()["status"] == "starting"
        ready = await bare.get("/readyz")
        assert ready.status_code == 503 and ready.json()["reason"] == "starting"

    async with running_app_client(app) as client:
        assert (await client.get("/startupz")).json() == {"status": "started"}
        assert (await client.get("/readyz")).json() == {"status": "ready"}

        app.state.drain.begin_drain()
        draining = await client.get("/readyz")
        assert draining.status_code == 503 and draining.json()["reason"] == "draining"
        # Alive while draining -- an orchestrator must not restart a draining pod.
        assert (await client.get("/livez")).status_code == 200
        assert (await client.get("/metrics")).status_code == 200

        refused = await client.post(
            "/v1/chat/completions",
            json={"model": "openai:gpt-5.4", "messages": [{"role": "user", "content": "hi"}]},
            headers={"X-Gateway-API-Key": DATA_SCIENCE_KEY},
        )
        assert refused.status_code == 503
        assert refused.json()["error"]["type"] == "service_draining"
        assert refused.headers["retry-after"] == "1"

    # After shutdown the readiness gate closes again.
    assert app.state.startup_complete is False


async def test_readyz_reports_redis_down_and_exports_the_gauge(app):
    async with running_app_client(app) as client:
        metrics = app.state.metrics
        assert (await client.get("/readyz")).status_code == 200
        assert metrics.redis_ping_ok._value.get() == 1

        async def _down():
            raise ConnectionError("redis is down")

        app.state.redis.ping = _down
        resp = await client.get("/readyz")
        assert resp.status_code == 503
        assert resp.json()["reason"] == "redis_unreachable"
        assert metrics.redis_ping_ok._value.get() == 0


async def test_livez_does_not_touch_redis(app):
    """A Redis outage must never get every pod restarted."""
    async with running_app_client(app) as client:

        async def _down():
            raise ConnectionError("redis is down")

        app.state.redis.ping = _down
        assert (await client.get("/livez")).status_code == 200


async def test_lifespan_wires_listener_status_for_all_four_channels(app):
    async with running_app_client(app):
        await asyncio.sleep(0.1)
        channels = set(app.state.listener_status)
        assert len(channels) == 4
        assert all(s.connected for s in app.state.listener_status.values())


async def test_background_work_outlives_its_caller_and_can_be_awaited():
    drain = DrainState()
    done: list[int] = []

    async def billing():
        await asyncio.sleep(0.05)
        done.append(1)

    drain.spawn_background(billing())
    assert done == []
    await drain.wait_background(1.0)
    assert done == [1]
    assert not drain._background  # reference released once finished
