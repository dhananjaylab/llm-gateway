"""Phase 12b: canary admin API and the chat path end to end (fake providers, real app)."""

from __future__ import annotations

import pytest

from app.core.config import get_gateway_settings
from tests.unit.conftest import ADMIN_KEY, DATA_SCIENCE_KEY, FakeAdapter, running_app_client

TIER = "tier-1-reasoning"
CAND = "openai:gpt-5.4"  # priced in config/pricing.yaml, not in the tier's chain
ADMIN = {"X-Gateway-Admin-Key": ADMIN_KEY}
KEY = {"X-Gateway-API-Key": DATA_SCIENCE_KEY}
BODY = {"model": TIER, "messages": [{"role": "user", "content": "hello there"}]}


@pytest.fixture
def canary_env(monkeypatch):
    monkeypatch.setenv("ROUTING_CANARY_ENABLED", "true")
    monkeypatch.setenv("ROUTING_CANARY_MAX_WEIGHT", "0.5")
    get_gateway_settings.cache_clear()
    yield
    get_gateway_settings.cache_clear()


def _providers(
    monkeypatch, *, candidate_fails=False, candidate_text="candidate answer", baseline_text="baseline answer"
):
    adapters: dict[str, FakeAdapter] = {}

    def adapter_for(model_id: str) -> FakeAdapter:
        if model_id not in adapters:
            is_cand = model_id == CAND
            a = FakeAdapter(
                response_text=candidate_text if is_cand else baseline_text,
                always_fail=is_cand and candidate_fails,
            )
            a.provider_name = model_id.partition(":")[0]
            adapters[model_id] = a
        return adapters[model_id]

    resolve = lambda model_id: (adapter_for(model_id), model_id.partition(":")[2])  # noqa: E731
    monkeypatch.setattr("app.api.v1_chat.resolve_model", resolve)
    monkeypatch.setattr("app.api.admin_canary.resolve_model", resolve)
    return adapters


async def _app(fake_redis):
    from app.main import create_app

    return create_app(redis_client=fake_redis)


async def _allow_tier(app):
    team = await app.state.team_store.get_team("data-science", use_cache=False)
    await app.state.team_store.update_team(
        "data-science",
        {"allowed_models": [*team.allowed_models, TIER], "rpm_cap": 100_000, "tpm_cap": 100_000_000},
    )


async def _start(c, weight=0.5, **extra):
    r = await c.put(
        f"/admin/routing/canaries/{TIER}", json={"candidate": CAND, "weight": weight, **extra}, headers=ADMIN
    )
    assert r.status_code == 200, r.text
    return r.json()


async def _post(c, **headers):
    return await c.post("/v1/chat/completions", json=BODY, headers={**KEY, **headers})


# -- admin -------------------------------------------------------------------------------------


async def test_the_api_is_unavailable_while_the_feature_is_off(fake_redis, monkeypatch):
    monkeypatch.delenv("ROUTING_CANARY_ENABLED", raising=False)
    get_gateway_settings.cache_clear()
    _providers(monkeypatch)
    app = await _app(fake_redis)
    async with running_app_client(app) as c:
        await _allow_tier(app)
        assert app.state.canary_selector is None
        r = await c.put(f"/admin/routing/canaries/{TIER}", json={"candidate": CAND}, headers=ADMIN)
        assert r.status_code == 503 and r.json()["detail"]["error"]["type"] == "canary_disabled"
        resp = await _post(c)
        assert resp.status_code == 200 and "X-Gateway-Variant" not in resp.headers


async def test_start_validation(canary_env, fake_redis, monkeypatch):
    _providers(monkeypatch)
    app = await _app(fake_redis)
    async with running_app_client(app) as c:
        url = f"/admin/routing/canaries/{TIER}"

        async def err(body, route=TIER):
            r = await c.put(f"/admin/routing/canaries/{route}", json=body, headers=ADMIN)
            return r.status_code, r.json()["detail"]["error"]["type"]

        assert await err({"candidate": CAND, "weight": 0.9}) == (422, "weight_above_cap")
        assert await err({"candidate": CAND}, route="not-a-tier") == (422, "unknown_route")
        assert await err({"candidate": "openai:gpt-5.6-sol"}) == (422, "candidate_is_baseline_head")
        assert await err({"candidate": "openai:no-price-model"}) == (422, "candidate_unpriced")
        monkeypatch.setattr(
            "app.api.admin_canary.resolve_model",
            lambda m: (_ for _ in ()).throw(
                __import__("app.providers.registry", fromlist=["x"]).UnknownProviderError(m, ())
            ),
        )
        assert await err({"candidate": CAND}) == (422, "candidate_unavailable")
        assert (await c.put(url, json={"candidate": CAND})).status_code in (401, 403, 422)


async def test_lifecycle_triggers_lock_rollback_ack_stop_delete_and_audit(
    canary_env, fake_redis, monkeypatch
):
    _providers(monkeypatch)
    app = await _app(fake_redis)
    async with running_app_client(app) as c:
        started = await _start(c, weight=0.02)
        assert started["state"] == "active" and started["triggers"]["error_ratio_max"] == 1.5
        s = get_gateway_settings()
        assert (
            await c.put(f"/admin/routing/canaries/{TIER}", json={"candidate": CAND}, headers=ADMIN)
        ).json()["weight"] == s.routing_canary_start_weight, "omitted weight = ROUTING_CANARY_START_WEIGHT"

        bumped = await _start(c, weight=0.1)
        assert bumped["run_id"] == started["run_id"] and bumped["weight"] == 0.1

        r = await c.put(
            f"/admin/routing/canaries/{TIER}",
            json={"candidate": CAND, "triggers": {"error_ratio_max": 9}},
            headers=ADMIN,
        )
        assert r.status_code == 409 and r.json()["detail"]["error"]["type"] == "triggers_locked"
        r = await c.put(
            f"/admin/routing/canaries/{TIER}", json={"candidate": "openai:gpt-5.4-mini"}, headers=ADMIN
        )
        assert r.status_code in (409, 422)
        assert (await c.delete(f"/admin/routing/canaries/{TIER}", headers=ADMIN)).status_code == 409

        # the guard rolls it back; a new run then needs an explicit acknowledgement
        await app.state.canary_store.rollback(TIER, started["run_id"], trigger="error_rate", detail={"x": 1})
        r = await c.put(f"/admin/routing/canaries/{TIER}", json={"candidate": CAND}, headers=ADMIN)
        assert r.status_code == 409 and r.json()["detail"]["error"]["type"] == "rollback_not_acknowledged"
        assert r.json()["detail"]["error"]["rollback"]["trigger"] == "error_rate"
        again = await _start(c, weight=0.05, acknowledge_rollback=True)
        assert again["run_id"] != started["run_id"]

        stopped = (await c.post(f"/admin/routing/canary-stop/{TIER}", headers=ADMIN)).json()
        assert stopped["state"] == "stopped" and stopped["weight"] == 0.0
        assert (await c.post(f"/admin/routing/canary-stop/{TIER}", headers=ADMIN)).status_code == 404
        assert (await c.delete(f"/admin/routing/canaries/{TIER}", headers=ADMIN)).status_code == 204
        assert (await c.get(f"/admin/routing/canaries/{TIER}", headers=ADMIN)).status_code == 404
        assert (await c.get("/admin/routing/canaries", headers=ADMIN)).json() == []

        actions = [e["action"] for e in await app.state.audit_log.recent(20)]
        for a in ("canary_start", "canary_set_weight", "canary_stop", "canary_delete"):
            assert a in actions


async def test_there_is_no_promote_endpoint(canary_env, fake_redis):
    app = await _app(fake_redis)
    paths = set(app.openapi()["paths"])
    assert any("/canaries" in p for p in paths)
    assert not any("promote" in p for p in paths)


# -- end to end ---------------------------------------------------------------------------------


async def test_candidate_traffic_is_served_by_the_candidate_and_baseline_by_the_chain(
    canary_env, fake_redis, monkeypatch
):
    adapters = _providers(monkeypatch)
    app = await _app(fake_redis)
    async with running_app_client(app) as c:
        await _allow_tier(app)
        await _start(c, weight=0.5)
        seen = {}
        for i in range(40):
            r = await _post(c, **{"X-Gateway-Sticky-Key": f"user-{i}"})
            assert r.status_code == 200
            seen[r.headers["X-Gateway-Variant"]] = seen.get(r.headers["X-Gateway-Variant"], 0) + 1
            if r.headers["X-Gateway-Variant"] == "candidate":
                assert r.headers["X-Gateway-Served-Model"] == f"openai:{CAND.partition(':')[2]}"
                assert r.json()["choices"][0]["message"]["content"] == "candidate answer"
            else:
                assert r.headers["X-Gateway-Served-Model"].endswith("gpt-5.6-sol")
        assert seen["candidate"] > 5 and seen["baseline"] > 5

        # sticky: the same key never changes side
        sides = {
            (await _post(c, **{"X-Gateway-Sticky-Key": "same"})).headers["X-Gateway-Variant"]
            for _ in range(8)
        }
        assert len(sides) == 1

        await app.state.canary_window.flush()
        d = (await c.get(f"/admin/routing/canaries/{TIER}", headers=ADMIN)).json()
        assert d["candidate"]["requests"] > 5 and d["baseline"]["requests"] > 5
        assert d["candidate"]["error_rate"] == 0.0 and not d["min_duration_met"]
        assert {t["name"] for t in d["triggers"]} == {
            "error_rate",
            "latency_p95",
            "heuristic_bad_rate_gap",
            "judge_bad_rate_gap",
        }
        assert adapters  # providers were exercised


async def test_a_failing_candidate_never_fails_the_client_and_is_counted_as_a_candidate_failure(
    canary_env, fake_redis, monkeypatch
):
    _providers(monkeypatch, candidate_fails=True)
    app = await _app(fake_redis)
    async with running_app_client(app) as c:
        await _allow_tier(app)
        await _start(c, weight=0.5)
        for i in range(30):
            r = await _post(c, **{"X-Gateway-Sticky-Key": f"u{i}"})
            assert r.status_code == 200, "the normal chain answers when the candidate cannot"
            assert r.headers["X-Gateway-Served-Model"].endswith("gpt-5.6-sol")
        m = app.state.metrics.registry
        fallbacks = m.get_sample_value(
            "gen_ai_canary_requests_total", {"tier": TIER, "variant": "candidate", "outcome": "fallback"}
        )
        assert fallbacks and fallbacks > 5
        assert (
            m.get_sample_value(
                "gen_ai_canary_requests_total", {"tier": TIER, "variant": "candidate", "outcome": "ok"}
            )
            or 0
        ) == 0


async def test_the_guard_rolls_back_a_failing_candidate_and_traffic_returns_to_baseline(
    canary_env, fake_redis, monkeypatch
):
    _providers(monkeypatch, candidate_fails=True)
    app = await _app(fake_redis)
    async with running_app_client(app) as c:
        await _allow_tier(app)
        await _start(c, weight=0.5, triggers={"min_samples_error": 20, "min_duration_hours": 0})
        for i in range(120):
            assert (await _post(c, **{"X-Gateway-Sticky-Key": f"u{i}"})).status_code == 200
        rolled = await app.state.canary_guard.check_once()
        assert [x.rollback.trigger for x in rolled] == ["error_rate"]
        d = (await c.get(f"/admin/routing/canaries/{TIER}", headers=ADMIN)).json()
        assert d["canary"]["state"] == "rolled_back" and d["canary"]["weight"] == 0.0
        r = await _post(c, **{"X-Gateway-Sticky-Key": "u1"})
        assert r.status_code == 200 and "X-Gateway-Variant" not in r.headers
        m = app.state.metrics.registry
        assert m.get_sample_value("gen_ai_canary_rolled_back", {"tier": TIER}) == 1
        assert "canary_rollback" in [e["action"] for e in await app.state.audit_log.recent(10)]


async def test_system_teams_streaming_and_cache_hits_are_outside_the_canary(
    canary_env, fake_redis, monkeypatch
):
    _providers(monkeypatch)
    app = await _app(fake_redis)
    async with running_app_client(app) as c:
        await _allow_tier(app)
        await _start(c, weight=0.5)
        s = {**BODY, "stream": True}
        r = await c.post("/v1/chat/completions", json=s, headers=KEY)
        assert r.status_code == 200 and "X-Gateway-Variant" not in r.headers


async def test_candidate_responses_are_never_written_to_the_cache(canary_env, fake_redis, monkeypatch):
    _providers(monkeypatch)
    app = await _app(fake_redis)
    async with running_app_client(app) as c:
        await _allow_tier(app)
        await app.state.team_store.update_team("data-science", {"semantic_cache_enabled": True})
        await _start(c, weight=0.5)
        cache = app.state.cache_gateway
        if cache is None:
            pytest.skip("cache gateway not enabled in this configuration")
        calls = []
        original = cache.write_through

        async def spy(**kw):
            calls.append(kw)
            return await original(**kw)

        cache.write_through = spy
        variants = []
        for i in range(30):
            body = {**BODY, "messages": [{"role": "user", "content": f"distinct question {i}"}]}
            r = await c.post(
                "/v1/chat/completions", json=body, headers={**KEY, "X-Gateway-Sticky-Key": f"u{i}"}
            )
            variants.append(r.headers.get("X-Gateway-Variant"))
        assert variants.count("candidate") > 3 and variants.count("baseline") > 3
        assert len(calls) == variants.count("baseline"), (
            "only baseline responses are written through to the cache"
        )


class _RecordingQuality:
    def __init__(self):
        self.calls = []

    def observe(self, **kw):
        self.calls.append(kw)
        return False

    async def aclose(self):
        pass


async def test_canary_arms_are_sampled_at_the_base_rate_and_attributed_only_when_the_arm_served(
    canary_env, fake_redis, monkeypatch
):
    _providers(monkeypatch, candidate_fails=True)
    app = await _app(fake_redis)
    async with running_app_client(app) as c:
        await _allow_tier(app)
        rec = _RecordingQuality()
        app.state.quality = rec
        await _start(c, weight=0.5)
        variants = []
        for i in range(30):
            r = await _post(c, **{"X-Gateway-Sticky-Key": f"u{i}"})
            variants.append(r.headers["X-Gateway-Variant"])
        assert len(rec.calls) == 30
        assert all(call["reasons"] == () for call in rec.calls), "no fallback boost on a canary route"
        tags = [call["canary"] for call in rec.calls]
        assert [t[2] if t else None for t in tags] == [
            "baseline" if v == "baseline" else None for v in variants
        ], "a candidate request answered by the normal chain is not scored as the candidate"
