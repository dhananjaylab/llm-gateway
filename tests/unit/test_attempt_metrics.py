"""Phase 13a: per-attempt and per-team metrics, and the circuit gauge refresh."""

from __future__ import annotations

import asyncio

import pytest

from app.core.config import get_gateway_settings
from app.observability import circuit_gauge
from app.observability.attempts import ObservedHealthTracker, begin_attempts
from app.observability.metrics import build_metrics
from app.providers.base import ProviderError
from app.resilience.circuit_breaker import CircuitBreaker
from tests.unit.conftest import DATA_SCIENCE_KEY, FakeAdapter, running_app_client

TIER = "tier-1-reasoning"
PRIMARY = "openai:gpt-5.6-sol"
SECOND = "anthropic:claude-sonnet-5"
KEY = {"X-Gateway-API-Key": DATA_SCIENCE_KEY}


class BreaksMidStream(FakeAdapter):
    async def stream(self, payload, *, request, provider_model):
        self.call_count += 1
        async for chunk in super().stream(payload, request=request, provider_model=provider_model):
            yield chunk
            raise ProviderError("connection lost", status_code=502, retryable=True, error_type="timeout")


def _providers(monkeypatch, **by_link):
    """by_link: {"primary": adapter, "second": adapter}; each reports its real provider name."""
    links = {PRIMARY: by_link.get("primary"), SECOND: by_link.get("second")}
    for link, adapter in links.items():
        if adapter is not None:
            adapter.provider_name = link.partition(":")[0]

    def resolve(model_id):
        return links[model_id], model_id.partition(":")[2]

    monkeypatch.setattr("app.api.v1_chat.resolve_model", resolve)


async def _allow(app, *models):
    await app.state.team_store.update_team(
        "data-science", {"allowed_models": list(models), "rpm_cap": 100_000, "tpm_cap": 100_000_000}
    )


async def _chat(client, model=TIER, **extra):
    body = {"model": model, "messages": [{"role": "user", "content": "hi"}], **extra}
    return await client.post("/v1/chat/completions", json=body, headers=KEY)


def _attempts(app, route, link, outcome) -> float:
    provider, _, model = link.partition(":")
    labels = {"route": route, "provider": provider, "model": model, "outcome": outcome}
    return app.state.metrics.registry.get_sample_value("gen_ai_provider_attempts_total", labels) or 0.0


def _timed(app, link, outcome, mode) -> float:
    provider, _, model = link.partition(":")
    labels = {"provider": provider, "model": model, "outcome": outcome, "mode": mode}
    name = "gen_ai_provider_attempt_duration_seconds_count"
    return app.state.metrics.registry.get_sample_value(name, labels) or 0.0


async def test_a_forced_failover_shows_the_primary_failure_in_metrics(app, monkeypatch):
    _providers(monkeypatch, primary=FakeAdapter(always_fail=True), second=FakeAdapter())
    async with running_app_client(app) as client:
        await _allow(app, TIER)
        assert (await _chat(client)).status_code == 200
        exposed = (await client.get("/metrics")).text

    assert _attempts(app, TIER, PRIMARY, "error") == 1, "one per link, however many retries it took"
    assert _attempts(app, TIER, SECOND, "success") == 1
    assert _timed(app, PRIMARY, "error", "unary") == 1 and _timed(app, SECOND, "success", "unary") == 1
    assert 'gen_ai_provider_attempts_total{model="gpt-5.6-sol",outcome="error",provider="openai"' in exposed
    team = {"team_id": "data-science", "status": "200"}
    assert (
        app.state.metrics.registry.get_sample_value("gen_ai_team_request_duration_seconds_count", team) == 1
    )


async def test_a_link_skipped_for_an_open_circuit_is_counted(app, monkeypatch):
    monkeypatch.setenv("CIRCUIT_BREAKER_COOLDOWN_SECONDS", "60")
    get_gateway_settings.cache_clear()
    primary = FakeAdapter()
    _providers(monkeypatch, primary=primary, second=FakeAdapter())
    async with running_app_client(app) as client:
        await _allow(app, TIER)
        for _ in range(5):
            await app.state.circuit_breaker.record_failure(provider="openai", model="gpt-5.6-sol")
        assert (await _chat(client)).status_code == 200

    assert primary.call_count == 0
    assert _attempts(app, TIER, PRIMARY, "skipped_open") == 1
    assert _attempts(app, TIER, PRIMARY, "error") == 0
    assert _timed(app, PRIMARY, "error", "unary") == 0, "nothing was called, so nothing was timed"


async def test_a_request_for_a_named_model_is_route_direct(app, monkeypatch):
    _providers(monkeypatch, primary=FakeAdapter())
    async with running_app_client(app) as client:
        await _allow(app, PRIMARY)
        assert (await _chat(client, model=PRIMARY)).status_code == 200
    assert _attempts(app, "direct", PRIMARY, "success") == 1


async def test_a_streamed_request_is_counted_and_timed_as_a_stream(app, monkeypatch):
    _providers(monkeypatch, primary=FakeAdapter(always_fail=True), second=FakeAdapter())
    async with running_app_client(app) as client:
        await _allow(app, TIER)
        response = await _chat(client, stream=True)
        assert response.status_code == 200 and '"finish_reason":"stop"' in response.text
    assert _attempts(app, TIER, PRIMARY, "error") == 1
    assert _attempts(app, TIER, SECOND, "success") == 1
    assert _timed(app, SECOND, "success", "stream") == 1


async def test_a_stream_that_breaks_part_way_is_a_stream_error_not_a_second_attempt(app, monkeypatch):
    _providers(monkeypatch, primary=BreaksMidStream(), second=FakeAdapter())
    async with running_app_client(app) as client:
        await _allow(app, TIER)
        await _chat(client, stream=True)
    assert _attempts(app, TIER, PRIMARY, "stream_error") == 1
    assert _attempts(app, TIER, PRIMARY, "success") == 0, "one outcome per link"
    assert _attempts(app, TIER, PRIMARY, "error") == 0
    assert _timed(app, PRIMARY, "success", "stream") == 1, "the first chunk did arrive"


class _Quiet:
    async def record_outcome(self, **kw):
        pass


def _count(metrics, outcome) -> float:
    labels = {"route": "unknown", "provider": "p", "model": "m", "outcome": outcome}
    return metrics.registry.get_sample_value("gen_ai_provider_attempts_total", labels) or 0.0


async def test_a_stream_success_is_counted_once_and_only_when_the_stream_ends():
    metrics = build_metrics()
    tracker = ObservedHealthTracker(_Quiet(), metrics)
    ctx = begin_attempts(None, "x", stream=True)
    await tracker.record_outcome(provider="p", model="m", ok=True, latency_ms=5.0)
    assert _count(metrics, "success") == 0, "it can still break"
    ctx.finish()
    ctx.finish()
    assert _count(metrics, "success") == 1


async def test_a_stream_that_never_finishes_cleanly_still_counts_when_closed(app, monkeypatch):
    """A client that goes away mid-stream is not a provider failure."""
    _providers(monkeypatch, primary=FakeAdapter())

    async def gone(self):
        return True

    async with running_app_client(app) as client:
        await _allow(app, TIER)
        monkeypatch.setattr("starlette.requests.Request.is_disconnected", gone)
        await _chat(client, stream=True)
    assert _attempts(app, TIER, PRIMARY, "success") == 1
    assert _attempts(app, TIER, PRIMARY, "stream_error") == 0


async def test_one_requests_success_does_not_carry_into_the_next(app, monkeypatch):
    primary = FakeAdapter()
    _providers(monkeypatch, primary=primary, second=FakeAdapter())
    async with running_app_client(app) as client:
        await _allow(app, TIER)
        await _chat(client)
        primary.always_fail = True
        await _chat(client, temperature=0.9)
    assert _attempts(app, TIER, PRIMARY, "error") == 1
    assert _attempts(app, TIER, PRIMARY, "stream_error") == 0


async def test_an_attempt_is_counted_even_if_the_health_tracker_fails():
    class Broken:
        async def record_outcome(self, **kw):
            raise RuntimeError("redis is gone")

    metrics = build_metrics()
    tracker = ObservedHealthTracker(Broken(), metrics)
    begin_attempts(None, "x", stream=False)
    with pytest.raises(RuntimeError):
        await tracker.record_outcome(provider="p", model="m", ok=False, latency_ms=5.0)
    labels = {"route": "unknown", "provider": "p", "model": "m", "outcome": "error"}
    assert metrics.registry.get_sample_value("gen_ai_provider_attempts_total", labels) == 1


async def test_health_probes_are_not_counted_as_attempts(app):
    async with running_app_client(app):
        await app.state.health_tracker.record_outcome(
            provider="openai", model="gpt-5.6-sol", ok=False, latency_ms=1.0
        )
    assert _attempts(app, "unknown", PRIMARY, "error") == 0


# -- circuit gauge -----------------------------------------------------------------------------


def _gauge(app, link):
    provider, _, model = link.partition(":")
    labels = {"provider": provider, "model": model}
    return app.state.metrics.registry.get_sample_value("gen_ai_circuit_breaker_state", labels)


async def _open_from_another_pod(redis, link):
    other = CircuitBreaker(redis, failure_threshold=5, window_size=10, cooldown_seconds=60)
    provider, _, model = link.partition(":")
    for _ in range(5):
        await other.record_failure(provider=provider, model=model)


async def test_the_refresh_reports_a_circuit_another_pod_opened(app, fake_redis):
    async with running_app_client(app):
        await _open_from_another_pod(fake_redis, PRIMARY)
        await circuit_gauge.refresh_once(
            metrics=app.state.metrics,
            circuit_breaker=app.state.circuit_breaker,
            tiers_config=app.state.tiers_config,
        )
    assert _gauge(app, PRIMARY) == 2
    assert _gauge(app, SECOND) == 0, "every configured link gets a series, not only the used ones"


async def test_the_refresh_runs_in_the_background(app, fake_redis, monkeypatch):
    monkeypatch.setenv("CIRCUIT_GAUGE_REFRESH_SECONDS", "0.05")
    get_gateway_settings.cache_clear()
    async with running_app_client(app):
        await _open_from_another_pod(fake_redis, PRIMARY)
        await asyncio.sleep(0.2)
        assert _gauge(app, PRIMARY) == 2


async def test_the_refresh_can_be_turned_off(app, fake_redis, monkeypatch):
    monkeypatch.setenv("CIRCUIT_GAUGE_REFRESH_SECONDS", "0")
    get_gateway_settings.cache_clear()
    async with running_app_client(app):
        await _open_from_another_pod(fake_redis, PRIMARY)
        await asyncio.sleep(0.1)
        assert _gauge(app, PRIMARY) is None


async def test_the_refresh_loop_survives_a_redis_error():
    class Flaky:
        calls = 0

        async def list_status(self, pairs):
            self.calls += 1
            raise ConnectionError("down")

    class Tiers:
        def all_links(self):
            return []

    flaky = Flaky()
    task = asyncio.create_task(
        circuit_gauge.run_forever(
            metrics=build_metrics(), circuit_breaker=flaky, tiers_config=Tiers(), interval=0.01
        )
    )
    await asyncio.sleep(0.1)
    assert not task.done() and flaky.calls >= 2
    task.cancel()
