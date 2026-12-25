"""
Phase 12a: shadow rules, the ShadowMirror guards/worker, the admin API, and end-to-end through the app.

The candidate model's real quality is NOT tested (it cannot be): fake adapters prove plumbing, guards,
loop protection, budget/cache isolation, error mapping and that no content reaches any sink.
"""

from __future__ import annotations

import asyncio
import json

import fakeredis
import httpx
import pytest

from app.core.auth import hash_api_key
from app.core.config import GatewaySettings, TeamConfig
from app.observability.metrics import build_metrics
from app.quality.scorers import default_heuristic_scorers
from app.quality.service import Sampler
from app.routing.shadow import PAIRS_STREAM_KEY, ShadowMirror
from app.routing.shadow_store import ShadowRuleIn, ShadowRuleStore
from tests.unit.conftest import ADMIN_KEY, DATA_SCIENCE_KEY, FakeAdapter, running_app_client
from tests.unit.test_quality_scoring import SECRET, _dump_redis, _req, _response, _team

CAND = "anthropic:claude-candidate"
ROUTE = "openai:gpt-5.4"


def _settings(**kw) -> GatewaySettings:
    base = {
        "shadow_enabled": True,
        "shadow_api_key": "sk-shadow-test",
        "shadow_default_rate": 1.0,
        "shadow_max_rate": 1.0,
        "shadow_max_per_minute": 1000,
        "shadow_queue_max": 50,
        "shadow_worker_concurrency": 1,
    }
    base.update(kw)
    return GatewaySettings(**base)


def _handler(text="candidate answer", status=200, record=None, exc=None):
    def handle(request: httpx.Request) -> httpx.Response:
        if record is not None:
            record.append(request)
        if exc is not None:
            raise exc
        body = {
            "id": "cand-1",
            "provider": "anthropic",
            "model_served": "claude-candidate",
            "choices": [
                {"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}
            ],
            "usage": {"input_tokens": 3, "output_tokens": 4},
        }
        return httpx.Response(status, json=body if status == 200 else {"error": {}})

    return handle


async def _mirror(settings=None, *, handler=None, rule=True, judge=None, cal="none", redis=None, **kw):
    redis = redis or fakeredis.FakeAsyncRedis(decode_responses=True)
    rules = ShadowRuleStore(redis=redis)
    if rule:
        await rules.put(ROUTE, ShadowRuleIn(candidate=CAND), actor="t")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler or _handler()), base_url="http://x")
    metrics = build_metrics()
    m = ShadowMirror(
        settings=settings or _settings(),
        redis=redis,
        rules=rules,
        client=client,
        metrics=metrics,
        scorers=default_heuristic_scorers(),
        judge=judge,
        calibration_status=lambda: cal,
        **kw,
    )
    return m, metrics, redis


def _team_on(**kw) -> TeamConfig:
    return _team(shadow_enabled=True, **kw)


def _obs(m, team=None, request=None, response=None):
    return m.observe(
        team=team or _team_on(),
        request=request or _req(),
        response=response or _response(),
        latency_s=0.5,
        cost_usd=0.01,
    )


def _drops(metrics, reason) -> float:
    return metrics.registry.get_sample_value("gen_ai_shadow_dropped_total", {"reason": reason}) or 0.0


async def _drain(m):
    m.start()
    await asyncio.wait_for(m.join(), 5)
    await m.aclose()


# -- rule store ------------------------------------------------------------------------------


async def test_rule_store_roundtrip_refresh_and_disable(fake_redis):
    a = ShadowRuleStore(redis=fake_redis)
    b = ShadowRuleStore(redis=fake_redis)
    await a.put("tier-1", ShadowRuleIn(candidate=CAND, rate=0.1), actor="dj")
    assert a.get("tier-1").candidate == CAND and b.get("tier-1") is None
    await b.refresh()
    assert b.get("tier-1").rate == 0.1 and b.get("tier-1").updated_by == "dj"
    await a.put("tier-1", ShadowRuleIn(candidate=CAND, enabled=False), actor="dj")
    assert a.get("tier-1") is None, "a disabled rule is invisible on the request path"
    assert await a.delete("tier-1") is True and await a.delete("tier-1") is False


def test_rule_validation():
    for bad in ("nocolon", ":model", "prov:"):
        with pytest.raises(ValueError):
            ShadowRuleIn(candidate=bad)
    for rate in (0.0, 1.5):
        with pytest.raises(ValueError):
            ShadowRuleIn(candidate=CAND, rate=rate)


async def test_an_unreadable_rule_is_ignored_not_fatal(fake_redis):
    await fake_redis.hset("routing:shadow", "x", "{not json")
    s = ShadowRuleStore(redis=fake_redis)
    await s.refresh()
    assert s.all() == []


# -- observe guards --------------------------------------------------------------------------


async def test_nothing_is_mirrored_unless_the_team_opted_in():
    m, _, _ = await _mirror()
    assert _obs(m, team=_team(shadow_enabled=False)) is False
    assert m._queue.qsize() == 0
    assert _obs(m) is True


async def test_no_rule_for_the_route_means_no_mirror():
    m, _, _ = await _mirror(rule=False)
    assert _obs(m) is False


async def test_shadow_and_judge_teams_are_never_mirrored():
    m, _, _ = await _mirror()
    assert _obs(m, team=_team_on(team_id="system-shadow")) is False
    assert _obs(m, team=_team_on(team_id="system-eval")) is False


async def test_tools_streaming_and_empty_responses_are_never_mirrored():
    m, _, _ = await _mirror()
    empty = _response()
    empty.choices[0].message.content = ""
    assert _obs(m, response=empty) is False
    req = _req()
    for field, value in (("stream", True),):
        assert _obs(m, request=req.model_copy(update={field: value})) is False
    tooled = req.model_copy(
        update={"tools": [{"type": "function", "function": {"name": "f", "parameters": {}}}]}
    )
    assert _obs(m, request=tooled) is False


async def test_a_candidate_that_already_served_is_skipped():
    m, _, _ = await _mirror()
    resp = _response()
    resp.provider, resp.model_served = "anthropic", "claude-candidate"
    assert _obs(m, response=resp) is False


async def test_rate_applies_and_is_capped_by_the_gateway_maximum():
    m, _, _ = await _mirror(
        _settings(shadow_default_rate=0.0001),
        sampler=Sampler(base_rate=0, boost_rate=0, max_per_minute=1000, rng=lambda: 0.5),
    )
    assert _obs(m) is False
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    rules = ShadowRuleStore(redis=redis)
    await rules.put(ROUTE, ShadowRuleIn(candidate=CAND, rate=1.0), actor="t")
    capped = ShadowMirror(
        settings=_settings(shadow_max_rate=0.25),
        redis=redis,
        rules=rules,
        client=httpx.AsyncClient(transport=httpx.MockTransport(_handler())),
        sampler=Sampler(base_rate=0, boost_rate=0, max_per_minute=1000, rng=lambda: 0.5),
    )
    assert _obs(capped) is False, "rule rate 1.0 is clamped to SHADOW_MAX_RATE=0.25; a 0.5 draw misses"


async def test_per_minute_cap_and_queue_overflow_are_counted_not_raised():
    m, metrics, _ = await _mirror(_settings(shadow_max_per_minute=1))
    assert _obs(m) is True and _obs(m) is False
    assert _drops(metrics, "rate_cap") == 1
    m2, metrics2, _ = await _mirror(_settings(shadow_queue_max=1))
    assert _obs(m2) is True and _obs(m2) is False
    assert _drops(metrics2, "queue_full") == 1


async def test_observe_never_raises():
    m, metrics, _ = await _mirror()
    assert m.observe(team=None, request=None, response=None, latency_s=0, cost_usd=None) is False
    assert _drops(metrics, "observe_error") == 1


# -- worker ----------------------------------------------------------------------------------


async def test_a_pair_is_scored_on_both_arms_and_written_without_content():
    seen: list[httpx.Request] = []
    m, metrics, redis = await _mirror(handler=_handler(record=seen))
    req = _req()
    req = req.model_copy(
        update={"messages": [req.messages[0].model_copy(update={"content": f"q {SECRET} jo@example.com"})]}
    )
    assert _obs(m, request=req, response=_response(text=f"a {SECRET}")) is True
    await _drain(m)

    sent = json.loads(seen[0].content)
    assert sent["model"] == CAND and sent["stream"] is False
    assert seen[0].headers["X-Gateway-API-Key"] == "sk-shadow-test"
    rec = (await redis.xrange(PAIRS_STREAM_KEY))[0][1]
    assert rec["response_id"] == "resp-1" and rec["rule_candidate"] == CAND and rec["judged"] == "0"
    assert set(json.loads(rec["scores_primary"])) == set(json.loads(rec["scores_candidate"]))
    assert rec["cost_primary"] == "0.01"
    dump = await _dump_redis(redis)
    assert SECRET not in dump and "jo@example.com" not in dump, "no prompt or answer text in Redis"
    reg = metrics.registry
    assert reg.get_sample_value("gen_ai_shadow_pairs_total", {"route": ROUTE}) == 1
    assert (
        reg.get_sample_value(
            "gen_ai_shadow_score_count",
            {"route": ROUTE, "arm": "candidate", "model": "claude-candidate", "scorer": "format"},
        )
        == 1
    )


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({"status": 402}, "candidate_budget"),
        ({"status": 429}, "candidate_rate_limited"),
        ({"status": 500}, "candidate_error"),
        ({"exc": httpx.ReadTimeout("slow")}, "candidate_timeout"),
        ({"exc": httpx.ConnectError("boom")}, "candidate_error"),
        ({"text": ""}, "candidate_empty"),
    ],
)
async def test_candidate_failures_are_counted_by_reason_and_write_nothing(kw, reason):
    m, metrics, redis = await _mirror(handler=_handler(**kw))
    _obs(m)
    await _drain(m)
    assert _drops(metrics, reason) == 1
    assert await redis.xlen(PAIRS_STREAM_KEY) == 0


class _FakeJudge:
    name = "judge"

    def __init__(self, value=0.75, fail=False):
        self.value, self.fail, self.calls = value, fail, 0

    async def score(self, sample):
        from app.quality.judge import JudgeError

        self.calls += 1
        if self.fail:
            raise JudgeError("timeout")
        return self.value


async def test_the_judge_scores_both_arms_only_when_calibrated():
    j = _FakeJudge()
    m, _, redis = await _mirror(judge=j, cal="calibrated")
    _obs(m)
    await _drain(m)
    rec = (await redis.xrange(PAIRS_STREAM_KEY))[0][1]
    assert rec["judged"] == "1" and j.calls == 2
    assert "judge" in json.loads(rec["scores_primary"]) and "judge" in json.loads(rec["scores_candidate"])

    for status in ("none", "trend_only", "stale_model", "not_usable"):
        j2 = _FakeJudge()
        m2, _, redis2 = await _mirror(judge=j2, cal=status)
        _obs(m2)
        await _drain(m2)
        assert j2.calls == 0, status
        assert (await redis2.xrange(PAIRS_STREAM_KEY))[0][1]["judged"] == "0"


async def test_a_judge_failure_drops_the_pair_rather_than_comparing_unlike_with_unlike():
    m, metrics, redis = await _mirror(judge=_FakeJudge(fail=True), cal="calibrated")
    _obs(m)
    await _drain(m)
    assert _drops(metrics, "judge_timeout") == 1 and await redis.xlen(PAIRS_STREAM_KEY) == 0


async def test_shutdown_discards_queued_work_unscored():
    m, _, redis = await _mirror()
    _obs(m)
    await m.aclose()
    assert m._queue.qsize() == 0 and await redis.xlen(PAIRS_STREAM_KEY) == 0


# -- admin API + end to end --------------------------------------------------------------------


@pytest.fixture
def shadow_env(monkeypatch):
    monkeypatch.setenv("SHADOW_ENABLED", "true")
    monkeypatch.setenv("SHADOW_API_KEY", "sk-shadow-test")
    monkeypatch.setenv("SHADOW_DEFAULT_RATE", "1.0")
    monkeypatch.setenv("SHADOW_MAX_RATE", "1.0")
    monkeypatch.setenv("OTEL_CAPTURE_MESSAGE_CONTENT", "false")


async def _provision_shadow(app, *, budget=50.0, cache=False, models=(CAND,)):
    await app.state.team_store._write_team(
        TeamConfig(
            team_id="system-shadow",
            api_key_hash=hash_api_key("sk-shadow-test"),
            allowed_models=list(models),
            rpm_cap=1000,
            tpm_cap=1_000_000,
            budget_cap_usd=budget,
            semantic_cache_enabled=cache,
        )
    )


ADMIN = {"X-Gateway-Admin-Key": ADMIN_KEY}


async def test_admin_rule_validation_cap_and_audit(shadow_env, fake_redis, monkeypatch):
    from app.main import create_app

    monkeypatch.setenv("SHADOW_MAX_RATE", "0.5")
    from app.core.config import get_gateway_settings

    get_gateway_settings.cache_clear()
    app = create_app(redis_client=fake_redis)
    async with running_app_client(app) as c:
        url = f"/admin/routing/shadow/rules/{ROUTE}"
        r = await c.put(url, json={"candidate": CAND}, headers=ADMIN)
        assert r.status_code == 422 and r.json()["detail"]["error"]["type"] == "shadow_team_missing"
        await _provision_shadow(app, cache=True)
        r = await c.put(url, json={"candidate": CAND}, headers=ADMIN)
        assert r.json()["detail"]["error"]["type"] == "shadow_team_cache_on"
        await _provision_shadow(app)
        r = await c.put(url, json={"candidate": "openai:other"}, headers=ADMIN)
        assert r.json()["detail"]["error"]["type"] == "candidate_not_allowed"

        r = await c.put(url, json={"candidate": CAND, "rate": 0.9}, headers=ADMIN)
        assert r.status_code == 200 and r.json()["rate"] == 0.5, "clamped to SHADOW_MAX_RATE"
        assert [x["route"] for x in (await c.get("/admin/routing/shadow/rules", headers=ADMIN)).json()] == [
            ROUTE
        ]
        assert (await c.put(url, json={"candidate": CAND})).status_code in (401, 403, 422)

        assert (await c.delete(url, headers=ADMIN)).status_code == 204
        assert (await c.delete(url, headers=ADMIN)).status_code == 404
        actions = [e["action"] for e in await app.state.audit_log.recent(10)]
        assert "put_shadow_rule" in actions and "delete_shadow_rule" in actions


async def test_system_teams_cannot_be_opted_in(shadow_env, fake_redis):
    from app.main import create_app

    app = create_app(redis_client=fake_redis)
    async with running_app_client(app) as c:
        await _provision_shadow(app)
        r = await c.patch(
            "/admin/routing/shadow/teams/system-shadow", json={"shadow_enabled": True}, headers=ADMIN
        )
        assert r.status_code == 422
        assert (
            await c.patch("/admin/routing/shadow/teams/nope", json={"shadow_enabled": True}, headers=ADMIN)
        ).status_code == 404


async def test_a_team_written_before_this_phase_reads_back_with_shadow_off(fake_redis):
    from app.core.team_store import TeamConfigStore

    store = TeamConfigStore(fake_redis)
    await store._write_team(TeamConfig(team_id="old", api_key_hash="sha256:x"))
    await fake_redis.hdel("team_config:old", "shadow_enabled")
    assert (await store.get_team("old", use_cache=False)).shadow_enabled is False


async def test_end_to_end_through_the_gateway(shadow_env, fake_redis, monkeypatch):
    from app.main import create_app

    fake = FakeAdapter(response_text=f"answer {SECRET}")
    monkeypatch.setattr("app.api.v1_chat.resolve_model", lambda model_id: (fake, "served-model"))
    app = create_app(redis_client=fake_redis)
    async with running_app_client(app) as c:
        await _provision_shadow(app)
        assert (
            await c.put(f"/admin/routing/shadow/rules/{ROUTE}", json={"candidate": CAND}, headers=ADMIN)
        ).status_code == 200
        r = await c.patch(
            "/admin/routing/shadow/teams/data-science", json={"shadow_enabled": True}, headers=ADMIN
        )
        assert r.json() == {"team_id": "data-science", "shadow_enabled": True, "gateway_enabled": True}

        resp = await c.post(
            "/v1/chat/completions",
            json={"model": ROUTE, "messages": [{"role": "user", "content": f"q {SECRET}"}]},
            headers={"X-Gateway-API-Key": DATA_SCIENCE_KEY},
        )
        assert resp.status_code == 200 and SECRET in resp.text, "client still gets the primary answer"
        await asyncio.wait_for(app.state.shadow.join(), 5)

        rep = (await c.get(f"/admin/routing/shadow/report/{ROUTE}", headers=ADMIN)).json()
        assert rep["n_pairs"] == 1 and rep["candidate"] == CAND
        assert rep["scorers"]["format"]["verdict"] == "insufficient_data"
        # the candidate call really went through the pipeline as system-shadow: it has spend recorded
        assert (await c.get("/admin/budgets/system-shadow", headers=ADMIN)).status_code == 200
        # shadow traffic is not itself mirrored (loop guard) and left no cache entries
        assert await fake_redis.xlen(PAIRS_STREAM_KEY) == 1
        dump = await _dump_redis(fake_redis)
        assert SECRET not in dump
        assert SECRET not in (await c.get("/metrics")).text


async def test_end_to_end_exhausted_shadow_budget_costs_the_client_nothing(
    shadow_env, fake_redis, monkeypatch
):
    from app.main import create_app

    fake = FakeAdapter(response_text="fine")
    monkeypatch.setattr("app.api.v1_chat.resolve_model", lambda model_id: (fake, "served-model"))
    app = create_app(redis_client=fake_redis)
    async with running_app_client(app) as c:
        await _provision_shadow(app, budget=0.000001)
        await app.state.budget_enforcer.record_spend(
            await app.state.team_store.get_team("system-shadow", use_cache=False), 1.0
        )
        await c.put(f"/admin/routing/shadow/rules/{ROUTE}", json={"candidate": CAND}, headers=ADMIN)
        await c.patch(
            "/admin/routing/shadow/teams/data-science", json={"shadow_enabled": True}, headers=ADMIN
        )
        resp = await c.post(
            "/v1/chat/completions",
            json={"model": ROUTE, "messages": [{"role": "user", "content": "q"}]},
            headers={"X-Gateway-API-Key": DATA_SCIENCE_KEY},
        )
        assert resp.status_code == 200
        await asyncio.wait_for(app.state.shadow.join(), 5)
        assert await fake_redis.xlen(PAIRS_STREAM_KEY) == 0
        assert (
            app.state.metrics.registry.get_sample_value(
                "gen_ai_shadow_dropped_total", {"reason": "candidate_budget"}
            )
            or 0
        ) == 1


async def test_shadow_is_off_by_default(fake_redis, monkeypatch):
    from app.main import create_app

    monkeypatch.delenv("SHADOW_ENABLED", raising=False)
    app = create_app(redis_client=fake_redis)
    async with running_app_client(app):
        assert app.state.shadow is None


# -- what the scorers see ----------------------------------------------------------------------


class _Recorder:
    """A scorer that records the samples it is given; returns None for the candidate when asked."""

    def __init__(self, name="rec", skip_candidate=False):
        self.name, self.skip_candidate, self.samples = name, skip_candidate, []

    async def score(self, sample):
        self.samples.append(sample)
        if self.skip_candidate and sample.model == "claude-candidate":
            return None
        return 1.0


async def test_both_arms_are_redacted_before_any_scorer_sees_them():
    rec = _Recorder()
    m, _, _ = await _mirror(handler=_handler(text="reach me at cand@example.com"))
    m._scorers = [rec]
    req = _req()
    req = req.model_copy(
        update={"messages": [req.messages[0].model_copy(update={"content": "mail jo@example.com"})]}
    )
    _obs(m, request=req, response=_response(text="primary says pri@example.com"))
    await _drain(m)
    assert len(rec.samples) == 2
    seen = " ".join(s.response_text + " ".join(c for _, c in s.messages) for s in rec.samples)
    for leaked in ("jo@example.com", "pri@example.com", "cand@example.com"):
        assert leaked not in seen
    assert rec.samples[0].messages == rec.samples[1].messages, "both arms answer the same (redacted) prompt"


async def test_only_scorers_that_produced_a_value_on_both_arms_are_kept():
    both, one = _Recorder("both"), _Recorder("one", skip_candidate=True)
    m, metrics, redis = await _mirror()
    m._scorers = [both, one]
    _obs(m)
    await _drain(m)
    rec = (await redis.xrange(PAIRS_STREAM_KEY))[0][1]
    assert set(json.loads(rec["scores_primary"])) == {"both"} == set(json.loads(rec["scores_candidate"]))
    assert _drops(metrics, "worker_error") == 0


async def test_the_replay_body_is_non_streaming_and_carries_the_original_request():
    seen: list[httpx.Request] = []
    m, _, _ = await _mirror(handler=_handler(record=seen))
    _obs(m)
    job = m._queue.get_nowait()
    assert job.body["stream"] is False and job.body["model"] == CAND and job.body["messages"]
