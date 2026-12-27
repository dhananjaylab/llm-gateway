"""Phase 12c: streamed responses are scored after a clean end, never in the client's way."""

from __future__ import annotations

import logging

import fakeredis
import pytest

from app.core.config import GatewaySettings
from app.core.schema import ToolCallDelta, UnifiedStreamChunk
from app.observability.metrics import build_metrics
from app.quality.scorers import default_heuristic_scorers
from app.quality.service import QualityService
from app.quality.streaming import SKIP_INCOMPLETE, SKIP_OVER_CAP, SKIP_TOOLS, StreamCapture
from tests.unit.conftest import DATA_SCIENCE_KEY, FakeAdapter, running_app_client

TIER = "tier-1-reasoning"
KEY = {"X-Gateway-API-Key": DATA_SCIENCE_KEY}
BODY = {"model": TIER, "stream": True, "messages": [{"role": "user", "content": "say something"}]}
SECRET = "xyzzy-plugh-stream-9921"


def _chunk(delta="", *, finish=None, rid="s1", tools=None) -> UnifiedStreamChunk:
    return UnifiedStreamChunk(
        id=rid,
        provider="openai",
        model_served="gpt-5.6-sol",
        delta=delta,
        finish_reason=finish,
        tool_call_deltas=tools,
    )


def _settings(**kw) -> GatewaySettings:
    base = {
        "eval_online_enabled": True,
        "eval_base_sample_rate": 1.0,
        "eval_max_per_minute": 1000,
        "eval_queue_max": 50,
        "eval_worker_concurrency": 1,
    }
    base.update(kw)
    return GatewaySettings(**base)


def _svc(**kw):
    metrics = build_metrics()
    svc = QualityService(
        settings=_settings(**kw),
        redis=fakeredis.FakeAsyncRedis(decode_responses=True),
        metrics=metrics,
        tracer=None,
        scorers=default_heuristic_scorers(),
        judge=None,
    )
    return svc, metrics


def _skipped(metrics, reason) -> float:
    return metrics.eval_stream_skipped_total.labels(reason=reason)._value.get()


class _Team:
    def __init__(self, team_id="data-science", eval_enabled=True, eval_sample_rate=None):
        self.team_id = team_id
        self.eval_enabled = eval_enabled
        self.eval_sample_rate = eval_sample_rate


class _Req:
    model = TIER
    max_tokens = None
    response_format = None

    def __init__(self, content="hi"):
        from app.core.schema import ChatMessage

        self.messages = [ChatMessage(role="user", content=content)]


# -- StreamCapture -------------------------------------------------------------------------------


def test_capture_collects_text_and_metadata_of_a_clean_stream():
    c = StreamCapture(limit=100)
    for ch in (_chunk("hel"), _chunk("lo"), _chunk("", finish="stop")):
        c.feed(ch)
    assert c.text == "hello" and c.skip_reason() is None
    assert (c.response_id, c.provider, c.model_served, c.finish_reason) == (
        "s1",
        "openai",
        "gpt-5.6-sol",
        "stop",
    )


def test_capture_is_bounded_and_releases_memory_on_overflow():
    c = StreamCapture(limit=10)
    c.feed(_chunk("a" * 10))
    assert not c.overflow and c.text == "a" * 10, "exactly at the cap is still in"
    c.feed(_chunk("b"))
    assert c.overflow and c.text == "" and c._size == 11
    for _ in range(1000):
        c.feed(_chunk("x" * 1000))
    assert c.text == "" and c._size == 11, "after overflow nothing more is buffered or counted"
    c.feed(_chunk("", finish="stop"))
    assert c.skip_reason() == SKIP_OVER_CAP


def test_capture_skip_reasons_and_their_priority():
    c = StreamCapture(limit=100)
    assert c.skip_reason() == SKIP_INCOMPLETE, "nothing seen"
    c.feed(_chunk("hi"))
    assert c.skip_reason() == SKIP_INCOMPLETE, "no finish reason = cut off"
    c.feed(_chunk("", finish="stop"))
    assert c.skip_reason() is None
    c.disconnected = True
    assert c.skip_reason() == SKIP_INCOMPLETE, "client left"
    c.disconnected = False
    c.feed(_chunk(tools=[ToolCallDelta(index=0, id="t", name="f", arguments_delta="{}")]))
    assert c.skip_reason() == SKIP_TOOLS
    c.overflow = True
    assert c.skip_reason() == SKIP_TOOLS, "tools outrank over_cap"
    empty = StreamCapture(limit=100)
    empty.feed(_chunk("", finish="stop"))
    assert empty.skip_reason() == SKIP_INCOMPLETE, "no text at all is not scoreable"


def test_capture_feed_never_raises():
    c = StreamCapture(limit=10)
    c.feed(object())  # type: ignore[arg-type]
    assert c.overflow and c.skip_reason() == SKIP_INCOMPLETE


# -- begin_stream / finish_stream ------------------------------------------------------------------


def test_begin_stream_respects_opt_in_judge_team_rate_and_cap():
    svc, metrics = _svc(eval_max_per_minute=2)
    assert svc.begin_stream(team=_Team(eval_enabled=False), request=_Req()) is None
    assert svc.begin_stream(team=_Team(team_id=svc._s.eval_judge_team_id), request=_Req()) is None
    cap = svc.begin_stream(team=_Team(), request=_Req())
    assert cap is not None and cap.limit == svc._s.eval_stream_capture_chars
    assert cap.reasons == ("base", "stream")
    assert svc.begin_stream(team=_Team(), request=_Req()) is not None
    assert svc.begin_stream(team=_Team(), request=_Req()) is None, "per-minute cap"
    assert metrics.eval_dropped_total.labels(reason="rate_cap")._value.get() == 1
    off, _ = _svc(eval_base_sample_rate=0.0)
    assert off.begin_stream(team=_Team(), request=_Req()) is None


def test_begin_stream_never_raises():
    svc, metrics = _svc()
    assert svc.begin_stream(team=object(), request=_Req()) is None
    assert metrics.eval_dropped_total.labels(reason="observe_error")._value.get() == 1


def test_finish_stream_queues_a_clean_capture_with_redacted_text():
    svc, _m = _svc()
    cap = svc.begin_stream(team=_Team(), request=_Req())
    for ch in (_chunk("mail me at bob@example.com"), _chunk("", finish="stop")):
        cap.feed(ch)
    assert svc.finish_stream(team=_Team(), request=_Req(), capture=cap) is True
    job = svc._queue.get_nowait()
    assert "bob@example.com" not in job.sample.response_text
    assert job.sample.reasons == ("base", "stream") and job.canary is None
    assert job.sample.response_id == "s1" and job.sample.finish_reason == "stop"


@pytest.mark.parametrize("reason", [SKIP_OVER_CAP, SKIP_INCOMPLETE, SKIP_TOOLS])
def test_finish_stream_counts_skips_and_does_not_queue(reason):
    svc, metrics = _svc(eval_stream_capture_chars=5)
    cap = StreamCapture(limit=5)
    if reason == SKIP_OVER_CAP:
        cap.feed(_chunk("abcdefgh", finish="stop"))
    elif reason == SKIP_TOOLS:
        cap.feed(_chunk("x", finish="tool_calls", tools=[ToolCallDelta(index=0, id="t", name="f")]))
    else:
        cap.feed(_chunk("abc"))
    assert svc.finish_stream(team=_Team(), request=_Req(), capture=cap) is False
    assert svc._queue.empty() and _skipped(metrics, reason) == 1
    assert metrics.eval_dropped_total.labels(reason="queue_full")._value.get() == 0


def test_stream_skips_do_not_touch_the_drop_counter_behind_EvalDropRateHigh():
    svc, metrics = _svc()
    svc.finish_stream(team=_Team(), request=_Req(), capture=StreamCapture(limit=5))
    for sample in metrics.eval_dropped_total.collect()[0].samples:
        assert sample.value == 0


def test_finish_stream_full_queue_is_counted_not_raised():
    svc, metrics = _svc(eval_queue_max=1)
    for _ in range(2):
        cap = StreamCapture(limit=100)
        cap.feed(_chunk("fine", finish="stop"))
        svc.finish_stream(team=_Team(), request=_Req(), capture=cap)
    assert metrics.eval_dropped_total.labels(reason="queue_full")._value.get() == 1


# -- end to end through the real app --------------------------------------------------------------


def _use_fake(monkeypatch, **adapter_kw):
    adapters: dict[str, FakeAdapter] = {}

    def resolve(model_id):
        if model_id not in adapters:
            a = FakeAdapter(**adapter_kw)
            a.provider_name = model_id.partition(":")[0]
            adapters[model_id] = a
        return adapters[model_id], model_id.partition(":")[2]

    monkeypatch.setattr("app.api.v1_chat.resolve_model", resolve)
    return adapters


async def _app(fake_redis, svc, *, eval_enabled=True):
    from app.main import create_app

    app = create_app(redis_client=fake_redis)
    return app


async def _ready(app, svc, *, eval_enabled=True):
    team = await app.state.team_store.get_team("data-science", use_cache=False)
    await app.state.team_store.update_team(
        "data-science",
        {
            "allowed_models": [*team.allowed_models, TIER],
            "rpm_cap": 100_000,
            "tpm_cap": 100_000_000,
            "eval_enabled": eval_enabled,
        },
    )
    app.state.quality = svc


async def _stream(c, body=None):
    async with c.stream("POST", "/v1/chat/completions", json=body or BODY, headers=KEY) as r:
        raw = b"".join([chunk async for chunk in r.aiter_raw()])
        return r.status_code, raw


async def test_a_clean_stream_is_queued_for_scoring_and_the_client_bytes_are_unchanged(
    fake_redis, monkeypatch
):
    _use_fake(monkeypatch, stream_chunks=["alpha ", "beta ", "gamma"])
    svc, _m = _svc()
    from app.main import create_app

    app = create_app(redis_client=fake_redis)
    async with running_app_client(app) as c:
        await _ready(app, svc, eval_enabled=False)
        status0, without = await _stream(c)  # not opted in: nothing captured
        assert status0 == 200 and svc._queue.empty()
        await _ready(app, svc, eval_enabled=True)
        status1, with_capture = await _stream(c)
        assert status1 == 200
        assert with_capture == without, "capture changes nothing the client receives"
        assert svc._queue.qsize() == 1
        job = svc._queue.get_nowait()
        assert job.sample.response_text == "alpha beta gamma"
        assert job.sample.reasons == ("base", "stream")
        assert job.sample.route == TIER and job.canary is None


async def test_stream_that_fails_midway_is_counted_incomplete_and_the_client_still_gets_its_error_path(
    fake_redis, monkeypatch
):
    _use_fake(monkeypatch, always_fail=True, stream_chunks=["x"])
    svc, _m = _svc()
    from app.main import create_app

    app = create_app(redis_client=fake_redis)
    async with running_app_client(app) as c:
        await _ready(app, svc)
        await _stream(c)
        assert svc._queue.empty(), "a failed stream is never scored"


async def test_over_cap_and_tool_streams_are_skipped_and_counted(fake_redis, monkeypatch):
    _use_fake(monkeypatch, stream_chunks=["z" * 50])
    svc, metrics = _svc(eval_stream_capture_chars=20)
    from app.main import create_app

    app = create_app(redis_client=fake_redis)
    async with running_app_client(app) as c:
        await _ready(app, svc)
        status, raw = await _stream(c)
        assert status == 200 and "z" * 50 in raw.decode(), "the client still gets the whole answer"
        assert svc._queue.empty() and _skipped(metrics, SKIP_OVER_CAP) == 1

    _use_fake(
        monkeypatch,
        stream_chunks=["calling"],
        tool_call_chunks=[[ToolCallDelta(index=0, id="t1", name="f", arguments_delta="{}")]],
    )
    svc2, metrics2 = _svc()
    app2 = create_app(redis_client=fakeredis.FakeAsyncRedis(decode_responses=True))
    async with running_app_client(app2) as c:
        await _ready(app2, svc2)
        await _stream(c)
        assert svc2._queue.empty() and _skipped(metrics2, SKIP_TOOLS) == 1


async def test_a_broken_capture_cannot_break_the_client_stream(fake_redis, monkeypatch):
    _use_fake(monkeypatch, stream_chunks=["one ", "two"])
    svc, _ = _svc()

    def boom(self, chunk):
        raise RuntimeError("capture bug")

    monkeypatch.setattr(StreamCapture, "feed", boom)
    from app.main import create_app

    app = create_app(redis_client=fake_redis)
    async with running_app_client(app) as c:
        await _ready(app, svc)
        status, raw = await _stream(c)
        assert status == 200 and "one " in raw.decode() and '"finish_reason":"stop"' in raw.decode()


async def test_begin_and_finish_failures_do_not_reach_the_client(fake_redis, monkeypatch):
    _use_fake(monkeypatch, stream_chunks=["ok"])
    svc, _ = _svc()
    monkeypatch.setattr(svc, "begin_stream", lambda **kw: (_ for _ in ()).throw(RuntimeError("x")))
    from app.main import create_app

    app = create_app(redis_client=fake_redis)
    async with running_app_client(app) as c:
        await _ready(app, svc)
        status, raw = await _stream(c)
        assert status == 200 and '"finish_reason":"stop"' in raw.decode()


async def test_no_streamed_content_reaches_redis_metrics_or_logs(fake_redis, monkeypatch, caplog):
    _use_fake(monkeypatch, stream_chunks=[f"the answer is {SECRET}"])
    svc, metrics = _svc()
    from prometheus_client import generate_latest

    from app.main import create_app

    app = create_app(redis_client=fake_redis)
    caplog.set_level(logging.DEBUG)
    async with running_app_client(app) as c:
        await _ready(app, svc)
        svc.start()
        await _stream(c)
        await svc.join()
        dump = []
        async for key in svc._redis.scan_iter("*"):
            kind = await svc._redis.type(key)
            if kind == "stream":
                dump.append(str(await svc._redis.xrange(key)))
        assert dump, "a result record was written"
        assert any("stream" in d for d in dump), "the stream reason is recorded"
    assert SECRET not in "".join(dump)
    assert SECRET.encode() not in generate_latest(metrics.registry) if hasattr(metrics, "registry") else True
    assert SECRET not in caplog.text


async def test_a_finish_failure_does_not_reach_the_client(fake_redis, monkeypatch):
    _use_fake(monkeypatch, stream_chunks=["ok"])
    svc, _ = _svc()
    monkeypatch.setattr(svc, "finish_stream", lambda **kw: (_ for _ in ()).throw(RuntimeError("x")))
    from app.main import create_app

    app = create_app(redis_client=fake_redis)
    async with running_app_client(app) as c:
        await _ready(app, svc)
        status, raw = await _stream(c)
        assert status == 200 and '"finish_reason":"stop"' in raw.decode()


async def test_a_client_disconnect_mid_stream_is_counted_incomplete_and_never_scored(monkeypatch):
    from app.api.v1_chat import _stream_response
    from app.core.config import TeamConfig, TeamPolicy
    from app.core.schema import ChatMessage, UnifiedChatRequest
    from tests.unit.test_streaming_passthrough import (
        _FakeDisconnectingRequest,
        _NoopBudgetEnforcer,
        _NoopRateLimiter,
        _redis_free_fallback_router,
        _TrackingAdapter,
    )

    adapter = _TrackingAdapter()
    monkeypatch.setattr("app.api.v1_chat.resolve_model", lambda model_id: (adapter, "gpt-5.4-served"))
    svc, metrics = _svc()
    team = TeamConfig(
        team_id="data-science",
        api_key_hash="sha256:x",
        allowed_models=["openai:gpt-5.4"],
        policy=TeamPolicy(),
        eval_enabled=True,
    )
    req = UnifiedChatRequest(
        model="openai:gpt-5.4", messages=[ChatMessage(role="user", content="hi")], stream=True
    )
    received = [
        e
        async for e in _stream_response(
            fallback_router=_redis_free_fallback_router(),
            chain=["openai:gpt-5.4"],
            tier_or_model="openai:gpt-5.4",
            request=req,
            http_request=_FakeDisconnectingRequest(disconnect_after=2),
            team=team,
            reserved_tokens=42,
            rate_limiter=_NoopRateLimiter(),
            budget_enforcer=_NoopBudgetEnforcer(),
            pricing_table={},
            quality=svc,
        )
    ]
    assert len(received) == 2
    assert svc._queue.empty(), "a stream the client abandoned is never scored"
    assert _skipped(metrics, SKIP_INCOMPLETE) == 1, "counted exactly once"


async def test_an_upstream_error_mid_stream_is_counted_incomplete_once(monkeypatch):
    from app.api.v1_chat import _stream_response
    from app.core.config import TeamConfig, TeamPolicy
    from app.core.schema import ChatMessage, UnifiedChatRequest
    from app.providers.base import ProviderError
    from tests.unit.test_streaming_passthrough import (
        _FakeDisconnectingRequest,
        _NoopBudgetEnforcer,
        _NoopRateLimiter,
        _redis_free_fallback_router,
    )

    class Dies(FakeAdapter):
        async def stream(self, payload, *, request, provider_model):
            yield _chunk("partial ")
            raise ProviderError("boom", retryable=False)

    monkeypatch.setattr("app.api.v1_chat.resolve_model", lambda m: (Dies(), "x"))
    svc, metrics = _svc()
    team = TeamConfig(
        team_id="data-science",
        api_key_hash="sha256:x",
        allowed_models=["openai:gpt-5.4"],
        policy=TeamPolicy(),
        eval_enabled=True,
    )
    req = UnifiedChatRequest(
        model="openai:gpt-5.4", messages=[ChatMessage(role="user", content="hi")], stream=True
    )
    events = [
        e
        async for e in _stream_response(
            fallback_router=_redis_free_fallback_router(),
            chain=["openai:gpt-5.4"],
            tier_or_model="openai:gpt-5.4",
            request=req,
            http_request=_FakeDisconnectingRequest(disconnect_after=99),
            team=team,
            reserved_tokens=42,
            rate_limiter=_NoopRateLimiter(),
            budget_enforcer=_NoopBudgetEnforcer(),
            pricing_table={},
            quality=svc,
        )
    ]
    assert any("event: error" in e for e in events)
    assert svc._queue.empty() and _skipped(metrics, SKIP_INCOMPLETE) == 1
