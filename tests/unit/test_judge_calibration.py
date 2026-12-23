"""Phase 11c-2: the calibration record, its gauge, and the corrected bad-rate in GET /admin/evals."""

from __future__ import annotations

import json
import time

import pytest
from pydantic import ValidationError

from app.main import create_app
from app.observability.metrics import build_metrics
from app.quality.calibration import (
    CALIBRATION_KEY,
    CalibrationIn,
    CalibrationStore,
    build_record,
    status_for,
    verdict_from,
)
from app.quality.judge import RUBRIC_HASH
from app.quality.service import STREAM_KEY
from tests.unit.conftest import ADMIN_KEY, running_app_client

ADMIN = {"X-Gateway-Admin-Key": ADMIN_KEY}


def body(**kw) -> dict:
    base = {
        "judge_model": "tier-2-fast",
        "rubric_hash": RUBRIC_HASH,
        "cutoff": 0.25,
        "tp": 45,
        "fn": 5,
        "fp": 5,
        "tn": 45,
        "kappa": 0.8,
        "kappa_lo": 0.7,
        "kappa_hi": 0.9,
        "label_source": "unit test",
    }
    return base | kw


# -- verdict -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("table", "kappa_lo", "verdict"),
    [
        ((45, 5, 5, 45), 0.7, "usable"),
        ((45, 5, 5, 45), 0.59, "trend_only"),  # kappa just under the usable bar
        ((45, 5, 5, 45), 0.39, "not_usable"),
        ((32, 18, 18, 32), 0.65, "trend_only"),  # kappa fine but sensitivity lower bound < 0.7
        ((45, 5, 20, 30), 0.65, "trend_only"),  # specificity lower bound < 0.7
        ((29, 1, 0, 30), 0.9, "usable"),  # exactly 30 per class is enough
    ],
)
def test_verdict_thresholds(table, kappa_lo, verdict):
    assert verdict_from(*table, kappa_lo) == verdict


def test_verdict_is_refused_below_the_per_class_floor_or_without_a_kappa():
    assert verdict_from(20, 9, 1, 40, 0.9) is None  # 29 bad
    assert verdict_from(40, 10, 1, 28, 0.9) is None  # 29 good
    assert verdict_from(45, 5, 5, 45, None) is None


def test_the_record_ignores_any_client_supplied_verdict():
    rec = build_record(CalibrationIn(**body(kappa_lo=0.2, kappa_hi=0.9, verdict="usable")), actor="a")
    assert rec.verdict == "not_usable"
    assert "verdict" not in CalibrationIn.model_fields


def test_validation_rejects_other_cutoffs_small_classes_and_bad_intervals():
    for bad in (
        body(cutoff=0.5),
        body(tp=10, fn=5),
        body(fp=1, tn=20),
        body(kappa_lo=0.9, kappa_hi=0.5),
        body(kappa_lo=-2.0),
        body(tp=-1),
        body(kappa=0.1),
        body(kappa_lo=0.85, kappa_hi=0.95),
    ):
        with pytest.raises(ValidationError):
            CalibrationIn(**bad)


def test_status_binds_to_judge_model_and_rubric():
    rec = build_record(CalibrationIn(**body()), actor="a")
    assert status_for(rec, judge_model="tier-2-fast", rubric_hash=RUBRIC_HASH) == "calibrated"
    assert status_for(rec, judge_model="other", rubric_hash=RUBRIC_HASH) == "stale_model"
    assert status_for(rec, judge_model="tier-2-fast", rubric_hash="deadbeefdeadbeef") == "stale_rubric"
    assert status_for(None, judge_model="x", rubric_hash="y") == "none"
    trend = build_record(CalibrationIn(**body(kappa_lo=0.5)), actor="a")
    assert status_for(trend, judge_model="tier-2-fast", rubric_hash=RUBRIC_HASH) == "trend_only"


def test_rubric_hash_changes_with_the_rubric_wording(monkeypatch):
    import hashlib

    import app.quality.judge as judge

    altered = hashlib.sha256(f"v{judge.RUBRIC_VERSION}\n{judge._RUBRIC} extra".encode()).hexdigest()[:16]
    assert altered != judge.RUBRIC_HASH and len(judge.RUBRIC_HASH) == 16


# -- store + gauge -----------------------------------------------------------------------


class _S:
    eval_judge_model = "tier-2-fast"


async def test_store_round_trips_and_drives_the_gauge(fake_redis):
    m = build_metrics()
    store = CalibrationStore(redis=fake_redis, settings=_S(), metrics=m)
    assert await store.get() is None
    await store.refresh()
    assert m.registry.get_sample_value("gen_ai_eval_judge_calibrated") == 0.0
    rec = await store.put(CalibrationIn(**body()), actor="dj")
    assert rec.verdict == "usable" and rec.recorded_by == "dj"
    assert m.registry.get_sample_value("gen_ai_eval_judge_calibrated") == 1.0
    # the judge model is switched by config: the record no longer applies
    store._s = type("S2", (), {"eval_judge_model": "tier-1-smart"})()
    await store.refresh()
    assert store.status == "stale_model"
    assert m.registry.get_sample_value("gen_ai_eval_judge_calibrated") == 0.0


async def test_trend_only_is_not_calibrated_for_the_gauge(fake_redis):
    m = build_metrics()
    store = CalibrationStore(redis=fake_redis, settings=_S(), metrics=m)
    await store.put(CalibrationIn(**body(kappa_lo=0.5)), actor="dj")
    assert store.status == "trend_only"
    assert m.registry.get_sample_value("gen_ai_eval_judge_calibrated") == 0.0


async def test_an_unreadable_record_is_treated_as_none_and_a_redis_error_keeps_the_last_status(fake_redis):
    m = build_metrics()
    store = CalibrationStore(redis=fake_redis, settings=_S(), metrics=m)
    await store.put(CalibrationIn(**body()), actor="dj")
    await fake_redis.set(CALIBRATION_KEY, "{not json")
    assert await store.get() is None
    await store.refresh()
    assert store.status == "none"
    await store.put(CalibrationIn(**body()), actor="dj")

    async def boom(*a, **k):
        raise ConnectionError("redis down")

    store._redis = type("R", (), {"get": boom})()
    assert await store.refresh() == "calibrated"  # keeps the previous answer instead of flapping to 0


async def test_the_refresh_loop_picks_up_a_record_written_by_another_pod(fake_redis):
    import asyncio

    m = build_metrics()
    store = CalibrationStore(redis=fake_redis, settings=_S(), metrics=m, refresh_seconds=0.05)
    store.start()
    other_pod = CalibrationStore(redis=fake_redis, settings=_S(), metrics=build_metrics())
    await other_pod.put(CalibrationIn(**body()), actor="dj")
    for _ in range(40):
        if m.registry.get_sample_value("gen_ai_eval_judge_calibrated") == 1.0:
            break
        await asyncio.sleep(0.05)
    await store.aclose()
    assert m.registry.get_sample_value("gen_ai_eval_judge_calibrated") == 1.0


# -- admin API ---------------------------------------------------------------------------


def test_calibration_endpoints_need_the_admin_key(client):
    assert client.get("/admin/evals/calibration", headers={"X-Gateway-Admin-Key": "nope"}).status_code == 401
    assert client.put("/admin/evals/calibration", json=body()).status_code == 422
    assert (
        client.put(
            "/admin/evals/calibration", json=body(), headers={"X-Gateway-Admin-Key": "nope"}
        ).status_code
        == 401
    )


def test_put_then_get_round_trip_is_audited_and_holds_no_content(client, admin_headers):
    r = client.get("/admin/evals/calibration", headers=admin_headers)
    assert r.json()["status"] == "none" and r.json()["record"] is None
    assert r.json()["deployed_rubric_hash"] == RUBRIC_HASH
    r = client.put("/admin/evals/calibration", json=body(), headers=admin_headers)
    assert r.status_code == 200 and r.json()["status"] == "calibrated"
    rec = client.get("/admin/evals/calibration", headers=admin_headers).json()["record"]
    assert rec["verdict"] == "usable" and rec["sensitivity"] == pytest.approx(0.9)
    assert set(rec) <= {
        "judge_model", "rubric_hash", "cutoff", "tp", "fn", "fp", "tn", "kappa", "kappa_lo", "kappa_hi",
        "label_source", "verdict", "sensitivity", "sensitivity_lo", "specificity", "specificity_lo",
        "recorded_at", "recorded_by",
    }  # fmt: skip
    audit = client.get("/admin/audit", headers=admin_headers).json()
    row = next(a for a in audit if a["action"] == "put_eval_calibration")
    assert row["after"]["verdict"] == "usable" and row["before"] is None


def test_put_rejects_a_record_the_server_cannot_stand_behind(client, admin_headers):
    for bad in (body(cutoff=0.5), body(tp=3, fn=3), body(kappa_lo=1.5)):
        assert client.put("/admin/evals/calibration", json=bad, headers=admin_headers).status_code == 422
    assert client.get("/admin/evals/calibration", headers=admin_headers).json()["status"] == "none"


def test_a_record_for_another_model_reads_back_stale(client, admin_headers):
    client.put("/admin/evals/calibration", json=body(judge_model="someone-else"), headers=admin_headers)
    assert client.get("/admin/evals/calibration", headers=admin_headers).json()["status"] == "stale_model"
    client.put("/admin/evals/calibration", json=body(rubric_hash="0" * 16), headers=admin_headers)
    assert client.get("/admin/evals/calibration", headers=admin_headers).json()["status"] == "stale_rubric"


# -- corrected rate in GET /admin/evals --------------------------------------------------------


async def _seed_scores(redis, n_bad: int, n_good: int) -> None:
    for i in range(n_bad + n_good):
        await redis.xadd(
            STREAM_KEY,
            {
                "ts": str(time.time()),
                "team_id": "data-science",
                "response_id": f"r{i}",
                "route": "tier-1-smart",
                "provider": "openai",
                "model": "gpt",
                "reasons": "base",
                "scores": json.dumps({"format": 1.0, "judge": 0.0 if i < n_bad else 1.0}),
                "judge_model": "tier-2-fast",
            },
        )


async def test_evals_view_has_no_judge_rate_without_judge_scores(fake_redis):
    app = create_app(redis_client=fake_redis)
    async with running_app_client(app) as c:
        assert (await c.get("/admin/evals", headers=ADMIN)).json()["judge_bad_rate"] is None


async def test_evals_view_excludes_scores_from_another_judge_model(fake_redis):
    await _seed_scores(fake_redis, 30, 70)
    for i in range(100):
        await fake_redis.xadd(
            STREAM_KEY,
            {
                "ts": str(time.time()),
                "team_id": "old-model",
                "response_id": f"old{i}",
                "route": "tier-1-smart",
                "provider": "openai",
                "model": "gpt",
                "reasons": "base",
                "scores": json.dumps({"judge": 0.0}),
                "judge_model": "old-model",
            },
        )
    app = create_app(redis_client=fake_redis)
    async with running_app_client(app) as c:
        v = (await c.get("/admin/evals?limit=1000", headers=ADMIN)).json()["judge_bad_rate"]
    assert v["n_judge_scored"] == 100
    assert v["observed"] == pytest.approx(0.30)


async def test_evals_view_reports_observed_only_until_a_calibration_matches(fake_redis):
    await _seed_scores(fake_redis, 30, 170)
    app = create_app(redis_client=fake_redis)
    async with running_app_client(app) as c:
        v = (await c.get("/admin/evals?limit=1000", headers=ADMIN)).json()["judge_bad_rate"]
        assert v["status"] == "none" and v["corrected"] is None
        assert v["observed"] == pytest.approx(0.15) and "no calibration" in v["note"]
        await c.put("/admin/evals/calibration", json=body(judge_model="old-model"), headers=ADMIN)
        v = (await c.get("/admin/evals?limit=1000", headers=ADMIN)).json()["judge_bad_rate"]
        assert v["status"] == "stale_model" and v["corrected"] is None


async def test_evals_view_corrects_the_judge_rate_once_calibrated(fake_redis):
    await _seed_scores(fake_redis, 30, 170)
    app = create_app(redis_client=fake_redis)
    async with running_app_client(app) as c:
        await c.put("/admin/evals/calibration", json=body(), headers=ADMIN)
        v = (await c.get("/admin/evals?limit=1000", headers=ADMIN)).json()["judge_bad_rate"]
    assert v["status"] == "calibrated" and v["n_judge_scored"] == 200
    # observed 15%, sens = spec = 90% -> 6.25%
    assert v["corrected"] == pytest.approx(0.0625, abs=1e-6)
    assert v["ci_low"] <= v["corrected"] <= v["ci_high"]


async def test_evals_view_refuses_to_correct_a_near_chance_judge(fake_redis):
    await _seed_scores(fake_redis, 30, 170)
    app = create_app(redis_client=fake_redis)
    async with running_app_client(app) as c:
        chance = body(tp=26, fn=24, fp=24, tn=26, kappa=0.04, kappa_lo=-0.1, kappa_hi=0.2)
        await c.put("/admin/evals/calibration", json=chance, headers=ADMIN)
        v = (await c.get("/admin/evals?limit=1000", headers=ADMIN)).json()["judge_bad_rate"]
    assert v["status"] == "not_usable" and v["corrected"] is None


async def test_the_gauge_is_exported_and_follows_the_put(fake_redis):
    app = create_app(redis_client=fake_redis)
    async with running_app_client(app) as c:
        assert "gen_ai_eval_judge_calibrated 0.0" in (await c.get("/metrics")).text
        await c.put("/admin/evals/calibration", json=body(), headers=ADMIN)
        assert "gen_ai_eval_judge_calibrated 1.0" in (await c.get("/metrics")).text
