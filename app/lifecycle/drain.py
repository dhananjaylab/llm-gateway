"""
Graceful drain (Phase 10a, docs/PHASE10_KICKOFF_SCOPING.md Sec 4 / D3).

Sequence on SIGTERM (Kubernetes: after the `preStop` sleep):

    SIGTERM -> DrainState.begin_drain(timeout)
            -> /readyz starts returning 503 (load balancers stop sending traffic)
            -> NEW requests get 503 + Retry-After + Connection: close
            -> in-flight requests (including open SSE streams) keep running
            -> at `timeout`, whatever is still running is aborted CLEANLY:
               a stream gets a well-formed `event: error` SSE frame and a
               terminated body instead of a torn socket
            -> uvicorn's own `--timeout-graceful-shutdown` (set LONGER than
               the drain timeout) is only a backstop that should never fire

Design notes
- Pure ASGI, not `BaseHTTPMiddleware`: the latter wraps the response body
  and interferes with streaming/disconnect semantics, which is the one thing
  this gateway cannot get wrong.
- No extra task per request. The middleware runs the app inline; the drain
  deadline cancels the *request tasks* it registered, and each request's own
  middleware frame catches that cancellation and emits the closing frame in
  the same task. The normal (non-draining) path costs one set add/remove.
- Health, readiness and metrics paths are exempt: they must keep answering
  during drain, and must not count as in-flight work.
- This module does NOT touch the protected request path (fallback, limiter,
  budget, adapters). A cancelled stream unwinds through the same code path as
  a client disconnect, which Phase 7's partial-billing already handles.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import signal
from dataclasses import dataclass, field

logger = logging.getLogger("gateway.lifecycle.drain")

# Cancel message, for logs only: anyio's cancel scopes REPLACE it on the way
# down through Starlette's StreamingResponse, so nothing may rely on it.
DRAIN_ABORT_MESSAGE = "gateway drain deadline reached"

# ASGI-scope key under which the middleware publishes its per-request record.
# app/api/v1_chat.py reads `.aborted` from it to tell a drain abort (server-
# caused, counts against the availability SLO) from a plain client-disconnect
# cancellation. The scope dict is shared with everything downstream.
DRAIN_SCOPE_KEY = "gateway.drain_record"

EXEMPT_PATHS = frozenset({"/livez", "/healthz", "/readyz", "/startupz", "/metrics"})

_DRAINING_BODY = json.dumps(
    {"error": {"type": "service_draining", "message": "This gateway instance is shutting down; retry."}}
).encode()

_ABORT_FRAME = (
    "event: error\n"
    "data: "
    + json.dumps(
        {
            "error": {
                "type": "gateway_shutting_down",
                "message": "Stream interrupted: the gateway instance is shutting down. Retry the request.",
            }
        }
    )
    + "\n\n"
).encode()


@dataclass(eq=False)
class _ActiveRequest:
    task: asyncio.Task | None
    started: bool = False
    is_sse: bool = False
    aborted: bool = False


@dataclass
class DrainState:
    draining: bool = False
    in_flight: int = 0
    aborted_total: int = 0
    metrics: object | None = None
    _active: set = field(default_factory=set)
    _idle: asyncio.Event = field(default_factory=asyncio.Event)
    _abort_handle: asyncio.TimerHandle | None = None
    _background: set = field(default_factory=set)

    def __post_init__(self) -> None:
        self._idle.set()  # nothing in flight yet

    # -- metrics ---------------------------------------------------------

    def bind_metrics(self, metrics) -> None:
        self.metrics = metrics
        self._publish()

    def _publish(self) -> None:
        if self.metrics is not None:
            self.metrics.in_flight_requests.set(self.in_flight)
            self.metrics.draining.set(1 if self.draining else 0)

    # -- request accounting ----------------------------------------------

    def enter(self, record: _ActiveRequest) -> None:
        self.in_flight += 1
        self._active.add(record)
        self._idle.clear()
        self._publish()

    def exit(self, record: _ActiveRequest) -> None:
        self.in_flight -= 1
        self._active.discard(record)
        if self.in_flight <= 0:
            self.in_flight = 0
            self._idle.set()
        self._publish()

    async def wait_idle(self, timeout: float | None = None) -> bool:
        """True if every in-flight request finished within `timeout`."""
        try:
            await asyncio.wait_for(self._idle.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False

    # -- background work that must outlive a cancelled request ------------

    def spawn_background(self, coro) -> asyncio.Task:
        """Run `coro` as a tracked task that survives its caller's
        cancellation. Used for billing/reconciliation of an aborted stream:
        inside a cancelled anyio scope EVERY `await` is re-cancelled
        (level-triggered), so such work cannot be awaited in place -- it
        must be handed off. Strong reference held until done."""
        task = asyncio.ensure_future(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    async def wait_background(self, timeout: float = 5.0) -> None:
        pending = [t for t in self._background if not t.done()]
        if pending:
            await asyncio.wait(pending, timeout=timeout)

    # -- drain control ---------------------------------------------------

    def begin_drain(self, timeout_seconds: float | None = None, *, loop=None) -> None:
        """Idempotent. Flips readiness immediately; if `timeout_seconds` is
        given, schedules the clean-abort of anything still running then."""
        if self.draining:
            return
        self.draining = True
        logger.info(
            "drain started: %d request(s) in flight, abort deadline %s",
            self.in_flight,
            f"{timeout_seconds}s" if timeout_seconds is not None else "none",
        )
        self._publish()
        if timeout_seconds is not None:
            loop = loop or asyncio.get_running_loop()
            self._abort_handle = loop.call_later(timeout_seconds, self.abort_all)

    def abort_all(self) -> None:
        """Cancel every request still running; each request's own
        middleware frame turns the cancellation into a clean ending."""
        for record in list(self._active):
            if record.task is not None and not record.task.done():
                record.aborted = True
                self.aborted_total += 1
                record.task.cancel(DRAIN_ABORT_MESSAGE)
        if self._active:
            logger.warning("drain deadline reached: aborted %d in-flight request(s)", self.aborted_total)


class LifecycleMiddleware:
    """Counts in-flight HTTP requests, refuses new ones while draining, and
    turns the drain-deadline cancellation into a well-formed ending."""

    def __init__(self, app, drain: DrainState) -> None:
        self.app = app
        self.drain = drain

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope.get("path") in EXEMPT_PATHS:
            await self.app(scope, receive, send)
            return

        if self.drain.draining:
            await _send_draining_503(send)
            return

        record = _ActiveRequest(task=asyncio.current_task())
        scope[DRAIN_SCOPE_KEY] = record

        async def tracking_send(message) -> None:
            if message["type"] == "http.response.start":
                record.started = True
                for name, value in message.get("headers") or []:
                    if name.lower() == b"content-type" and value.lower().startswith(b"text/event-stream"):
                        record.is_sse = True
            await send(message)

        self.drain.enter(record)
        try:
            await self.app(scope, receive, tracking_send)
        except asyncio.CancelledError:
            if not record.aborted:
                raise
            # We asked for this cancellation: absorb it and finish the
            # response properly instead of leaving a torn socket.
            task = asyncio.current_task()
            if task is not None and hasattr(task, "uncancel"):
                task.uncancel()
            await _finish_aborted(record, send)
        finally:
            self.drain.exit(record)


async def _send_draining_503(send) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": 503,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(_DRAINING_BODY)).encode()),
                (b"retry-after", b"1"),
                (b"connection", b"close"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": _DRAINING_BODY})


async def _finish_aborted(record: _ActiveRequest, send) -> None:
    # Best-effort: the client may already be gone, in which case there is
    # nobody left to tell and the send raising is expected, not an error.
    with contextlib.suppress(Exception):
        if not record.started:
            await _send_draining_503(send)
        elif record.is_sse:
            await send({"type": "http.response.body", "body": _ABORT_FRAME, "more_body": True})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        # A non-SSE response that already started cannot be repaired; the
        # server will close the connection short, which is the honest signal.


def install_sigterm_drain(drain: DrainState, *, loop, timeout_seconds: float):
    """Chain a drain trigger in front of the server's own SIGTERM handler.

    uvicorn installs its handler with `signal.signal` before lifespan
    startup (and restores the previous one on exit), so by the time this
    runs `getsignal` returns uvicorn's. We call it AFTER flipping drain
    state; uvicorn then starts its normal shutdown exactly as before.

    Returns a callable that restores the previous handler. Does nothing
    (returns a no-op) when it cannot do so safely: not the main thread, or
    no Python-level handler to chain to (installing one over SIG_DFL would
    swallow SIGTERM and stop the process from ever exiting).
    """
    try:
        previous = signal.getsignal(signal.SIGTERM)
    except ValueError:
        return lambda: None
    if not callable(previous):
        logger.info("no chainable SIGTERM handler present; drain is not signal-triggered")
        return lambda: None

    def handler(signum, frame) -> None:
        loop.call_soon_threadsafe(drain.begin_drain, timeout_seconds)
        previous(signum, frame)

    try:
        signal.signal(signal.SIGTERM, handler)
    except ValueError:  # not in the main thread
        return lambda: None

    def restore() -> None:
        with contextlib.suppress(ValueError):
            signal.signal(signal.SIGTERM, previous)

    return restore
