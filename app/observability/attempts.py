"""
Phase 13a: count every provider attempt, including the ones a client never sees.

`requests_total` records one row per request, labelled with whoever finally answered. A request that
failed over from OpenAI to Anthropic shows up only as an Anthropic success, so nothing in /metrics says
OpenAI failed. These counters add one row per chain link tried:

  success       the link answered
  error         the link failed (after its retries), whether or not the chain moved on
  skipped_open  the circuit was open, so the link was skipped without a network call
  stream_error  the link started streaming and then failed part-way

How it is wired: FallbackRouter already reports each of these to its circuit breaker and health tracker.
The two wrappers below sit between the router and those objects and count what passes through, so
app/resilience/ is not modified. Only the router gets the wrappers. The background health prober keeps the
real tracker, so probes are not counted as traffic.

`route` and the "was this link already successful" memory travel in a context variable that
app/api/v1_chat.py sets just before it calls the router.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field

UNKNOWN_ROUTE = "unknown"
DIRECT_ROUTE = "direct"  # the client named a provider:model instead of a tier


@dataclass
class AttemptContext:
    route: str
    mode: str  # "stream" | "unary"
    succeeded: set[tuple[str, str]] = field(default_factory=set)


_current: ContextVar[AttemptContext | None] = ContextVar("gateway_attempt_context", default=None)


def route_label(app_state, requested_model: str) -> str:
    """The tier name, or "direct". Model ids are already the `model` label, so they are not repeated."""
    tiers_config = getattr(app_state, "tiers_config", None)
    if tiers_config is None:  # an app.state assembled by hand; a label is never worth failing a request
        return UNKNOWN_ROUTE
    return requested_model if tiers_config.chain_for(requested_model) else DIRECT_ROUTE


def begin_attempts(app_state, requested_model: str, *, stream: bool) -> None:
    _current.set(
        AttemptContext(route=route_label(app_state, requested_model), mode="stream" if stream else "unary")
    )


class _Wrapper:
    def __init__(self, inner, metrics) -> None:
        self._inner = inner
        self._metrics = metrics

    def __getattr__(self, name):  # everything not counted goes straight to the real object
        return getattr(self._inner, name)

    def _count(self, provider: str, model: str, outcome: str) -> None:
        if self._metrics is None:
            return
        ctx = _current.get()
        self._metrics.provider_attempts_total.labels(
            route=ctx.route if ctx else UNKNOWN_ROUTE, provider=provider, model=model, outcome=outcome
        ).inc()


class ObservedCircuitBreaker(_Wrapper):
    async def allow_request(self, *, provider: str, model: str) -> bool:
        allowed = await self._inner.allow_request(provider=provider, model=model)
        if not allowed:
            self._count(provider, model, "skipped_open")
        return allowed


class ObservedHealthTracker(_Wrapper):
    async def record_outcome(self, *, provider: str, model: str, ok: bool, latency_ms: float) -> None:
        # Count first: a Redis problem inside the real tracker must not lose the metric.
        ctx = _current.get()
        pair = (provider, model)
        if ok:
            outcome = "success"
            if ctx is not None:
                ctx.succeeded.add(pair)
        elif ctx is not None and pair in ctx.succeeded:
            outcome = "stream_error"  # the router's second report for a stream that broke part-way
        else:
            outcome = "error"
        self._count(provider, model, outcome)
        # A mid-stream failure carries no timing of its own (the router reports 0), so it is not observed.
        if self._metrics is not None and outcome != "stream_error":
            self._metrics.provider_attempt_duration_seconds.labels(
                provider=provider,
                model=model,
                outcome=outcome,
                mode=ctx.mode if ctx else "unary",
            ).observe(latency_ms / 1000.0)
        await self._inner.record_outcome(provider=provider, model=model, ok=ok, latency_ms=latency_ms)
