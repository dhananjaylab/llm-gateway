"""Phase 12b: canary state, window counters, rollback guard and selector (no HTTP)."""

from __future__ import annotations

import asyncio

import fakeredis
import pytest

from app.core.config import GatewaySettings
from app.observability.metrics import build_metrics
from app.routing.canary_store import CanaryIn, CanaryStore, CanaryTriggers
from app.routing.guard import CanaryGuard, evaluate, newcombe_diff_lower
from app.routing.selector import RouteVariantSelector
from app.routing.window import LAT_EDGES, CanaryWindow, Totals, bucket_index, quantile

CAND = "anthropic:claude-candidate"
TIER = "tier-1-reasoning"
CHAIN = ["openai:gpt-5.6-sol", "anthropic:claude-sonnet-5", "ollama:llama3.2"]


def _settings(**kw) -> GatewaySettings:
    return GatewaySettings(**kw)


def _redis():
    return fakeredis.FakeAsyncRedis(decode_responses=True)


def _totals(n=0, err=0, scored=0, bad=0, jscored=0, jbad=0, lat=None):
    t = Totals(n=n, err=err, scored=scored, bad=bad, jscored=jscored, jbad=jbad)
    for seconds, count in (lat or {}).items():
        t.lat[bucket_index(seconds)] += count
    return t


# -- histogram ---------------------------------------------------------------------------------


def test_latency_buckets_cover_the_range_and_round_up_by_at_most_one_step():
    assert bucket_index(0.0) == 0 and bucket_index(1e6) == len(LAT_EDGES) - 1
    for s in (0.06, 0.2, 1.0, 3.3, 45.0):
        i = bucket_index(s)
        assert LAT_EDGES[i] >= s > (LAT_EDGES[i - 1] if i else 0.0)
        assert LAT_EDGES[i] / s < 1.13


def test_quantile_reads_the_bucket_edge_and_empty_is_none():
    t = _totals(lat={0.2: 95, 5.0: 5})
    assert quantile(t.lat, 0.5) == LAT_EDGES[bucket_index(0.2)]
    assert quantile(t.lat, 0.99) == LAT_EDGES[bucket_index(5.0)]
    assert quantile([0] * len(LAT_EDGES), 0.95) is None


# -- trigger maths -----------------------------------------------------------------------------

T = CanaryTriggers()


def _by(results):
    return {r.name: r for r in results}


def test_error_trigger_needs_samples_a_real_ratio_and_a_confident_difference():
    few = _by(evaluate(T, _totals(n=49), _totals(n=49, err=40), judge_calibrated=False))
    assert not few["error_rate"].evaluated and not few["error_rate"].breached

    same = _by(evaluate(T, _totals(n=500, err=25), _totals(n=500, err=25), judge_calibrated=False))
    assert same["error_rate"].evaluated and not same["error_rate"].breached

    worse = _by(evaluate(T, _totals(n=500, err=10), _totals(n=500, err=60), judge_calibrated=False))
    assert worse["error_rate"].breached

    # ratio 2x but tiny absolute numbers: Wilson lower bound does not clear the baseline -> no breach
    noisy = _by(evaluate(T, _totals(n=50, err=1), _totals(n=50, err=2), judge_calibrated=False))
    assert noisy["error_rate"].evaluated and not noisy["error_rate"].breached


def test_error_trigger_handles_a_zero_error_baseline():
    r = _by(evaluate(T, _totals(n=400, err=0), _totals(n=400, err=40), judge_calibrated=False))["error_rate"]
    assert r.breached
    r = _by(evaluate(T, _totals(n=400, err=0), _totals(n=400, err=1), judge_calibrated=False))["error_rate"]
    assert not r.breached


def test_latency_trigger_uses_served_requests_and_the_p95_ratio():
    base = _totals(n=100, lat={0.5: 100})
    slow = _totals(n=100, lat={0.5: 90, 2.0: 10})
    assert _by(evaluate(T, base, slow, judge_calibrated=False))["latency_p95"].breached
    ok = _totals(n=100, lat={0.5: 100})
    assert not _by(evaluate(T, base, ok, judge_calibrated=False))["latency_p95"].breached
    few = _totals(n=100, lat={2.0: 49})
    assert not _by(evaluate(T, base, few, judge_calibrated=False))["latency_p95"].evaluated


def test_quality_trigger_needs_a_confident_gap_not_a_point_estimate():
    assert newcombe_diff_lower(30, 100, 5, 100) > 0.05
    assert newcombe_diff_lower(8, 100, 5, 100) < 0.05
    big = _by(evaluate(T, _totals(scored=300, bad=15), _totals(scored=300, bad=75), judge_calibrated=False))
    assert big["heuristic_bad_rate_gap"].breached
    small = _by(evaluate(T, _totals(scored=300, bad=15), _totals(scored=300, bad=24), judge_calibrated=False))
    assert not small["heuristic_bad_rate_gap"].breached
    few = _by(evaluate(T, _totals(scored=99, bad=1), _totals(scored=99, bad=90), judge_calibrated=False))
    assert not few["heuristic_bad_rate_gap"].evaluated


def test_the_judge_trigger_exists_only_while_the_judge_is_calibrated():
    base, cand = _totals(jscored=300, jbad=15), _totals(jscored=300, jbad=90)
    off = _by(evaluate(T, base, cand, judge_calibrated=False))["judge_bad_rate_gap"]
    assert not off.evaluated and not off.breached and "not calibrated" in off.note
    assert _by(evaluate(T, base, cand, judge_calibrated=True))["judge_bad_rate_gap"].breached


def test_trigger_inputs_are_validated():
    for bad in (
        {"error_ratio_max": 1.0},
        {"min_samples_quality": 5},
        {"window_minutes": 1},
        {"quality_gap_min": 0},
    ):
        with pytest.raises(ValueError):
            CanaryTriggers(**bad)


# -- store -------------------------------------------------------------------------------------


async def _store(redis=None, **kw):
    s = CanaryStore(redis=redis or _redis(), settings=_settings(**kw), metrics=build_metrics())
    await s.refresh()  # startup does this; a store that has never read Redis is (correctly) degraded
    return s


async def test_a_new_canary_is_visible_to_other_pods_after_refresh():
    r = _redis()
    a, b = await _store(r), await _store(r)
    c = await a.create(TIER, CanaryIn(candidate=CAND), weight=0.05, actor="dj")
    assert a.get_active(TIER).run_id == c.run_id and b.get_active(TIER) is None
    await b.refresh()
    assert b.get_active(TIER).weight == 0.05


async def test_only_one_of_many_concurrent_rollbacks_wins_and_it_ends_at_weight_zero():
    r = _redis()
    pods = [await _store(r) for _ in range(6)]
    c = await pods[0].create(TIER, CanaryIn(candidate=CAND), weight=0.05, actor="dj")
    for p in pods[1:]:
        await p.refresh()
    results = await asyncio.gather(
        *[p.rollback(TIER, c.run_id, trigger="error_rate", detail={}) for p in pods]
    )
    assert sum(x is not None for x in results) == 1
    final = await pods[0].read(TIER)
    assert final.state == "rolled_back" and final.weight == 0.0 and final.rollback.trigger == "error_rate"


async def test_a_rollback_never_touches_a_newer_run_or_a_stopped_canary():
    s = await _store()
    old = await s.create(TIER, CanaryIn(candidate=CAND), weight=0.05, actor="dj")
    stopped = await s.stop(old, actor="dj")
    assert await s.rollback(TIER, old.run_id, trigger="x", detail={}) is None
    new = await s.create(TIER, CanaryIn(candidate=CAND), weight=0.02, actor="dj")
    assert await s.rollback(TIER, stopped.run_id, trigger="x", detail={}) is None
    assert (await s.read(TIER)).state == "active" and (await s.read(TIER)).run_id == new.run_id


async def test_a_state_that_cannot_be_read_pins_the_canary_to_zero():
    s = await _store(routing_stale_after_seconds=0.05)
    await s.create(TIER, CanaryIn(candidate=CAND), weight=0.05, actor="dj")
    await s.refresh()
    assert s.get_active(TIER) is not None
    await asyncio.sleep(0.08)
    assert s.degraded and s.get_active(TIER) is None
    await s.refresh()
    assert not s.degraded and s.get_active(TIER) is not None


async def test_a_blind_guard_pins_and_recovers():
    s = await _store()
    await s.create(TIER, CanaryIn(candidate=CAND), weight=0.05, actor="dj")
    s.set_guard_blind(True)
    assert s.get_active(TIER) is None
    s.set_guard_blind(False)
    assert s.get_active(TIER) is not None


async def test_unreadable_records_are_ignored():
    r = _redis()
    await r.hset("routing:canary", "x", "{nope")
    s = await _store(r)
    assert await s.refresh() and s.all() == []


# -- window ------------------------------------------------------------------------------------


async def test_counters_from_two_pods_sum_and_old_minutes_fall_out_of_the_window():
    r = _redis()
    now = [6000.0]
    a = CanaryWindow(redis=r, settings=_settings(), clock=lambda: now[0])
    b = CanaryWindow(redis=r, settings=_settings(), clock=lambda: now[0])
    for w in (a, b):
        for _ in range(10):
            w.record_request(TIER, "run1", "candidate", ok=True, latency_s=0.5)
        w.record_request(TIER, "run1", "candidate", ok=False, latency_s=None)
        w.record_quality(TIER, "run1", "candidate", bad=True, judge_bad=False)
        await w.flush()
    t = (await a.read(TIER, "run1", 30))["candidate"]
    assert (t.n, t.err, t.n_latency, t.scored, t.bad, t.jscored, t.jbad) == (22, 2, 20, 2, 2, 2, 0)
    now[0] += 31 * 60
    assert (await a.read(TIER, "run1", 30))["candidate"].n == 0
    assert (await a.read(TIER, "run2", 30))["candidate"].n == 0, "runs never share counters"


async def test_a_failed_flush_keeps_the_counts_for_the_next_attempt():
    class Broken:
        def pipeline(self, **_):
            raise ConnectionError("down")

    w = CanaryWindow(redis=Broken(), settings=_settings())
    w.record_request(TIER, "r", "baseline", ok=True, latency_s=0.1)
    assert await w.flush() is False
    w._redis = _redis()
    assert await w.flush() is True
    assert (await w.read(TIER, "r", 5))["baseline"].n == 1


def test_recording_never_raises_and_is_bounded():
    w = CanaryWindow(redis=None, settings=_settings(), clock=lambda: (_ for _ in ()).throw(RuntimeError()))
    w.record_request(TIER, "r", "baseline", ok=True, latency_s=0.1)  # clock explodes: swallowed
    w = CanaryWindow(redis=None, settings=_settings())
    from app.routing import window as win

    for i in range(win.MAX_BUFFER_KEYS + 50):
        w.record_request(f"t{i}", "r", "baseline", ok=True, latency_s=0.1)
    assert len(w._buf) == win.MAX_BUFFER_KEYS


# -- guard -------------------------------------------------------------------------------------


class _Audit:
    def __init__(self):
        self.rows = []

    async def record(self, **kw):
        self.rows.append(kw)


async def _rig(*, calibrated="none", triggers=None):
    r = _redis()
    settings = _settings()
    metrics = build_metrics()
    store = CanaryStore(redis=r, settings=settings, metrics=metrics)
    await store.refresh()
    window = CanaryWindow(redis=r, settings=settings)
    audit = _Audit()
    guard = CanaryGuard(
        store=store,
        window=window,
        settings=settings,
        metrics=metrics,
        audit=audit,
        calibration_status=lambda: calibrated,
    )
    canary = await store.create(TIER, CanaryIn(candidate=CAND, triggers=triggers), weight=0.05, actor="dj")
    return store, window, guard, audit, metrics, canary


def _feed(window, canary, variant, *, ok, bad, n=200, latency=0.5):
    for i in range(n):
        window.record_request(TIER, canary.run_id, variant, ok=i >= ok, latency_s=latency)
        window.record_quality(TIER, canary.run_id, variant, bad=i < bad, judge_bad=None)


async def test_a_degraded_candidate_is_rolled_back_audited_and_reported_once():
    store, window, guard, audit, metrics, c = await _rig()
    _feed(window, c, "baseline", ok=4, bad=4)
    _feed(window, c, "candidate", ok=60, bad=4)
    rolled = await guard.check_once()
    assert [x.tier for x in rolled] == [TIER] and rolled[0].rollback.trigger == "error_rate"
    assert store.get_active(TIER) is None and (await store.read(TIER)).weight == 0.0
    assert audit.rows[0]["actor"] == "system:canary-guard" and audit.rows[0]["action"] == "canary_rollback"
    assert (
        metrics.registry.get_sample_value(
            "gen_ai_canary_rollbacks_total", {"tier": TIER, "trigger": "error_rate"}
        )
        == 1
    )
    assert metrics.registry.get_sample_value("gen_ai_canary_rolled_back", {"tier": TIER}) == 1
    assert await guard.check_once() == [], "a rolled-back canary is not evaluated or reported again"
    assert len(audit.rows) == 1


async def test_a_quality_regression_rolls_back_on_the_heuristic_gap():
    _store, window, guard, _a, _m, c = await _rig()
    _feed(window, c, "baseline", ok=0, bad=10, n=300)
    _feed(window, c, "candidate", ok=0, bad=90, n=300)
    assert (await guard.check_once())[0].rollback.trigger == "heuristic_bad_rate_gap"


async def test_a_latency_regression_rolls_back():
    _store, window, guard, _a, _m, c = await _rig()
    _feed(window, c, "baseline", ok=0, bad=0, latency=0.5)
    _feed(window, c, "candidate", ok=0, bad=0, latency=1.5)
    assert (await guard.check_once())[0].rollback.trigger == "latency_p95"


async def test_a_healthy_or_quiet_canary_is_left_alone():
    store, window, guard, _a, _m, c = await _rig()
    _feed(window, c, "baseline", ok=4, bad=4)
    _feed(window, c, "candidate", ok=4, bad=4)
    assert await guard.check_once() == [] and store.get_active(TIER) is not None
    _store2, window2, guard2, _a2, _m2, c2 = await _rig()
    _feed(window2, c2, "candidate", ok=30, bad=30, n=30)  # terrible but far too few samples
    assert await guard2.check_once() == []


async def test_triggers_are_the_ones_registered_at_creation():
    strict = CanaryTriggers(error_ratio_max=1.1, min_samples_error=20)
    _store, window, guard, _a, _m, c = await _rig(triggers=strict)
    _feed(window, c, "baseline", ok=10, bad=0, n=200)
    _feed(window, c, "candidate", ok=22, bad=0, n=200)  # 11% vs 5%: only the strict trigger catches it
    assert (await guard.check_once())[0].rollback.trigger == "error_rate"


async def test_the_judge_only_gates_when_calibrated():
    for status, expect in (("none", []), ("calibrated", ["judge_bad_rate_gap"])):
        _store, window, guard, _a, _m, c = await _rig(calibrated=status)
        for i in range(300):
            window.record_quality(TIER, c.run_id, "baseline", bad=False, judge_bad=i < 15)
            window.record_quality(TIER, c.run_id, "candidate", bad=False, judge_bad=i < 90)
        got = [x.rollback.trigger for x in await guard.check_once()]
        assert got == expect, status


async def test_a_guard_that_cannot_read_pins_the_canary_and_recovers_on_its_own():
    store, window, guard, _a, metrics, _c = await _rig()
    good = window._redis
    window._redis = None  # reads blow up
    assert await guard.check_once() == []
    assert store.get_active(TIER) is None and store.degraded
    assert metrics.registry.get_sample_value("gen_ai_canary_guard_errors_total") == 1
    assert metrics.registry.get_sample_value("gen_ai_canary_degraded") == 1
    window._redis = good
    await guard.check_once()
    assert store.get_active(TIER) is not None and not store.degraded


# -- selector ----------------------------------------------------------------------------------


async def _selector(weight=0.5, **kw):
    s = await _store(**kw)
    c = await s.create(TIER, CanaryIn(candidate=CAND), weight=weight, actor="dj")
    return RouteVariantSelector(s), s, c


async def test_candidate_goes_first_and_the_normal_chain_stays_behind_it():
    sel, _s, _c = await _selector(weight=1.0)
    out = sel.select(team_id="t", route=TIER, chain=CHAIN, key="k")
    assert out.variant == "candidate" and out.chain == [CAND, *CHAIN]
    again = RouteVariantSelector(_s)
    chain_with_cand = [CHAIN[0], CAND, CHAIN[2]]
    assert again.select(team_id="t", route=TIER, chain=chain_with_cand, key="k").chain == [
        CAND,
        CHAIN[0],
        CHAIN[2],
    ]


async def test_assignment_is_deterministic_and_proportional():
    sel, _s, _c = await _selector(weight=0.2)
    picks = [sel.select(team_id="t", route=TIER, chain=CHAIN, key=f"k{i}").variant for i in range(4000)]
    assert picks == [
        sel.select(team_id="t", route=TIER, chain=CHAIN, key=f"k{i}").variant for i in range(4000)
    ]
    share = picks.count("candidate") / len(picks)
    assert 0.17 < share < 0.23
    other = RouteVariantSelector(_s)
    assert [other.select(team_id="t", route=TIER, chain=CHAIN, key="same").variant for _ in range(20)] == [
        other.select(team_id="t", route=TIER, chain=CHAIN, key="same").variant
    ] * 20, "a sticky key never flips sides within a run"


async def test_nothing_is_selected_when_it_should_not_be():
    sel, store, c = await _selector(weight=1.0)
    assert sel.select(team_id="system-shadow", route=TIER, chain=CHAIN) is None
    assert sel.select(team_id="system-eval", route=TIER, chain=CHAIN) is None
    assert sel.select(team_id="t", route="tier-2-fast", chain=CHAIN) is None
    assert sel.select(team_id="t", route=TIER, chain=[CAND, *CHAIN]) is None, (
        "candidate already heads the chain"
    )
    await store.stop(c, actor="dj")
    assert sel.select(team_id="t", route=TIER, chain=CHAIN) is None


async def test_a_zero_weight_never_sends_anything_to_the_candidate():
    sel, store, c = await _selector(weight=0.5)
    await store.set_weight(c, 1e-12, actor="dj")
    assert {sel.select(team_id="t", route=TIER, chain=CHAIN, key=f"k{i}").variant for i in range(500)} == {
        "baseline"
    }


def test_a_point_estimate_over_the_threshold_is_not_a_breach_until_the_interval_clears_it():
    # 12% vs 5% on 100 each: +7 points observed, but the 95% interval still includes zero
    noisy = _by(evaluate(T, _totals(scored=100, bad=5), _totals(scored=100, bad=12), judge_calibrated=False))
    assert not noisy["heuristic_bad_rate_gap"].breached
    # 35/300 vs 15/300: lower bound is positive (+2.3 points) but below the 5-point threshold
    mid = _by(evaluate(T, _totals(scored=300, bad=15), _totals(scored=300, bad=35), judge_calibrated=False))
    assert mid["heuristic_bad_rate_gap"].evaluated and not mid["heuristic_bad_rate_gap"].breached
    assert 0 < mid["heuristic_bad_rate_gap"].observed < 0.05


def test_latency_is_recorded_only_for_requests_the_arm_actually_served():
    w = CanaryWindow(redis=None, settings=_settings())
    w.record_request(TIER, "r", "candidate", ok=False, latency_s=0.5)
    assert all(not any(k.startswith("l") for k in row) for row in w._buf.values())
    w.record_request(TIER, "r", "candidate", ok=True, latency_s=0.5)
    assert any(k.startswith("l") for row in w._buf.values() for k in row)


async def test_a_lost_rollback_race_is_retried_not_dropped():
    from redis.exceptions import WatchError

    r = _redis()
    s = await _store(r)
    c = await s.create(TIER, CanaryIn(candidate=CAND), weight=0.05, actor="dj")
    real = r.pipeline
    state = {"failed": 0}

    def flaky(*a, **kw):
        pipe = real(*a, **kw)
        orig = pipe.execute

        async def execute(*ea, **ekw):
            if state["failed"] == 0:
                state["failed"] = 1
                raise WatchError("someone wrote in between")
            return await orig(*ea, **ekw)

        pipe.execute = execute
        return pipe

    r.pipeline = flaky
    done = await s.rollback(TIER, c.run_id, trigger="error_rate", detail={})
    assert state["failed"] == 1 and done is not None and done.state == "rolled_back"
