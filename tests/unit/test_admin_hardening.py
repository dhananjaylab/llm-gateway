"""Phase 13a hardening: admin key check, tier chain validation, pricing audit, rollback record."""

from __future__ import annotations

from app.core import config as config_module
from app.core.pricing_store import PricingStore
from app.providers import registry as registry_module
from tests.unit.conftest import ADMIN_KEY
from tests.unit.test_canary_core import _feed, _rig

HEADER = "X-Gateway-Admin-Key"


def _audit(client, headers):
    return client.get("/admin/audit", headers=headers).json()


# -- admin key ---------------------------------------------------------------------------------


def test_a_missing_or_empty_key_gets_the_same_answer_as_a_wrong_one(client):
    wrong = client.get("/admin/teams", headers={HEADER: "wrong"})
    for headers in ({}, {HEADER: ""}, {HEADER: ADMIN_KEY[:-1]}, {HEADER: ADMIN_KEY + "x"}):
        response = client.get("/admin/teams", headers=headers)
        assert (response.status_code, response.json()) == (401, wrong.json())


def test_a_non_ascii_key_is_refused_rather_than_crashing(client):
    assert client.get("/admin/teams", headers={HEADER: "clé".encode()}).status_code == 401


def test_a_non_ascii_configured_key_still_works(client, monkeypatch):
    monkeypatch.setenv("GATEWAY_ADMIN_KEY", "clé-secrète")
    config_module.reset_gateway_settings_cache()
    assert client.get("/admin/teams", headers={HEADER: "clé-secrète".encode()}).status_code == 200


def test_no_configured_key_locks_the_admin_api(client, monkeypatch):
    monkeypatch.setenv("GATEWAY_ADMIN_KEY", "")
    config_module.reset_gateway_settings_cache()
    assert client.get("/admin/teams", headers={HEADER: ""}).status_code == 401
    assert client.get("/admin/teams", headers={HEADER: ADMIN_KEY}).status_code == 401


# -- tier chains -------------------------------------------------------------------------------


def _patch_tier(client, headers, chain, tier="tier-2-fast"):
    return client.patch(f"/admin/tiers/{tier}", json={"chain": chain}, headers=headers)


def test_links_that_cannot_be_served_or_billed_are_refused_and_nothing_changes(client, admin_headers):
    before = client.get("/admin/tiers/tier-2-fast", headers=admin_headers).json()["chain"]
    for link, kind in (
        ("nonsense", "unknown_model_id"),
        ("mistral:large", "unknown_model_id"),
        ("openai:", "unknown_model_id"),
        ("openai:not-a-real-model", "unpriced_model"),
        ("openai:gpt-5.6-solx", "unpriced_model"),  # not a snapshot of gpt-5.6-sol
    ):
        response = _patch_tier(client, admin_headers, [*before, link])
        assert response.status_code == 422, link
        error = response.json()["detail"]["error"]
        assert (error["type"], error["links"]) == (kind, [link])
    assert client.get("/admin/tiers/tier-2-fast", headers=admin_headers).json()["chain"] == before
    assert [e for e in _audit(client, admin_headers) if e["action"] == "patch_tier"] == []


def test_priced_models_dated_snapshots_and_any_local_model_are_accepted(client, admin_headers):
    chain = ["openai:gpt-5.6-sol-2026-07-01", "openai:gpt-5.4", "ollama:some-local-model"]
    assert _patch_tier(client, admin_headers, chain).status_code == 200


def test_a_chain_can_be_reordered_after_a_provider_key_is_removed(client, admin_headers, monkeypatch):
    before = client.get("/admin/tiers/tier-2-fast", headers=admin_headers).json()["chain"]
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    config_module.reset_provider_settings_cache()
    registry_module.reset_registry_cache()
    assert _patch_tier(client, admin_headers, list(reversed(before))).status_code == 200
    refused = _patch_tier(client, admin_headers, [*before, "anthropic:claude-sonnet-5"])
    assert refused.status_code == 422  # adding a link of that provider is still refused


# -- pricing -----------------------------------------------------------------------------------

MODEL = "anthropic:claude-sonnet-5"


def _patch_price(client, headers, body):
    return client.patch(f"/admin/pricing/{MODEL}", json=body, headers=headers)


def test_the_audit_log_records_cache_rates(client, admin_headers):
    before = client.get(f"/admin/pricing/{MODEL}", headers=admin_headers).json()
    assert _patch_price(client, admin_headers, {"cache_read_per_million": 0.11}).status_code == 200
    entry = next(e for e in _audit(client, admin_headers) if e["action"] == "patch_pricing")
    assert entry["before"]["cache_read_per_million"] == before["cache_read_per_million"]
    assert entry["after"]["cache_read_per_million"] == 0.11
    assert entry["after"]["cache_write_per_million"] == before["cache_write_per_million"]


def test_null_removes_a_cache_rate_and_it_stays_removed(client, admin_headers):
    assert _patch_price(client, admin_headers, {"cache_read_per_million": 0.5}).status_code == 200
    response = _patch_price(client, admin_headers, {"cache_read_per_million": None})
    assert response.status_code == 200 and response.json()["cache_read_per_million"] is None

    async def reload_from_redis(app):
        table = {}
        await PricingStore(app.state.redis, table=table).refresh()
        return table[MODEL]

    assert client.portal.call(reload_from_redis, client.app).cache_read_per_million is None


def test_null_input_or_output_rate_is_ignored(client, admin_headers):
    before = client.get(f"/admin/pricing/{MODEL}", headers=admin_headers).json()
    response = _patch_price(client, admin_headers, {"input_per_million": None, "output_per_million": None})
    assert response.status_code == 200 and response.json() == before
    assert [e for e in _audit(client, admin_headers) if e["action"] == "patch_pricing"] == []


def test_fields_left_out_are_kept(client, admin_headers):
    before = client.get(f"/admin/pricing/{MODEL}", headers=admin_headers).json()
    after = _patch_price(client, admin_headers, {"input_per_million": 9.0}).json()
    assert after == {**before, "input_per_million": 9.0}


# -- canary rollback record --------------------------------------------------------------------


async def test_a_rollback_keeps_every_trigger_result_and_both_arms():
    store, window, guard, audit, _metrics, canary = await _rig()
    _feed(window, canary, "baseline", ok=4, bad=4)
    _feed(window, canary, "candidate", ok=60, bad=4)
    await guard.check_once()

    detail = (await store.read(canary.tier)).rollback.detail
    assert {r["name"] for r in detail["results"]} == {
        "error_rate",
        "latency_p95",
        "heuristic_bad_rate_gap",
        "judge_bad_rate_gap",
    }
    assert [r["name"] for r in detail["breached"]] == ["error_rate"]
    assert detail["arms"]["baseline"]["requests"] == 200 and detail["arms"]["candidate"]["requests"] == 200
    assert detail["arms"]["candidate"]["error_rate"] == 0.3
    assert detail["judge_calibrated"] is False and detail["window_minutes"] > 0
    assert audit.rows[0]["after"]["detail"] == detail, "the record can be deleted; the audit entry stays"
