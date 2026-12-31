"""Phase 13a: the console's read endpoints (teams, orgs, meta) and the typed report responses."""

from __future__ import annotations

import pytest

from app.api.admin_canary import ArmView, TriggerView
from app.api.admin_routing import LatencyRatioView, ScorerReportView, ShadowReportView
from app.core.config import TeamPolicy, get_gateway_settings
from app.routing.canary_store import CanaryTriggers
from app.routing.compare import build_report
from app.routing.guard import evaluate
from app.routing.window import Totals, arm_summary
from tests.unit.conftest import ADMIN_KEY

DIRECTORY_PATHS = ["/admin/teams", "/admin/teams/data-science", "/admin/orgs", "/admin/meta"]


@pytest.mark.parametrize("path", DIRECTORY_PATHS)
def test_directory_routes_need_the_admin_key(client, path):
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"X-Gateway-Admin-Key": "wrong"}).status_code == 401


def test_teams_are_listed_with_their_limits(client, admin_headers):
    teams = {t["team_id"]: t for t in client.get("/admin/teams", headers=admin_headers).json()}
    assert {"data-science", "product-eng"} <= set(teams)
    ds = client.get("/admin/teams/data-science", headers=admin_headers).json()
    assert ds == teams["data-science"]
    assert ds["rpm_cap"] > 0 and ds["org_id"] and isinstance(ds["allowed_models"], list)


async def _hashes(app) -> list[str]:
    store = app.state.team_store
    return [(await store.get_team(i)).api_key_hash for i in await store.all_team_ids()]


def test_no_admin_get_response_contains_a_key_hash_or_a_secret(client, admin_headers):
    """Walks every GET route under /admin, so a route added later is covered without editing this."""
    hashes = client.portal.call(_hashes, client.app)
    secrets = [*hashes, ADMIN_KEY, "test-openai-key", "test-anthropic-key", "test-gemini-key"]
    paths = [
        path.replace("{team_id}", "data-science")
        for path, ops in client.app.openapi()["paths"].items()
        if path.startswith("/admin") and "get" in ops
    ]
    assert set(DIRECTORY_PATHS) <= set(paths)
    seen_ok = 0
    for path in paths:
        response = client.get(path, headers=admin_headers)
        seen_ok += response.status_code == 200
        assert "api_key_hash" not in response.text, path
        for secret in secrets:
            assert secret not in response.text, path
    assert seen_ok >= 8


def test_the_system_prompt_prefix_is_not_returned(client, admin_headers):
    async def set_prefix(app):
        policy = TeamPolicy(pii_redaction=True, system_prompt_prefix="INTERNAL-PREFIX")
        await app.state.team_store.update_team("data-science", {"policy": policy})

    client.portal.call(set_prefix, client.app)
    response = client.get("/admin/teams/data-science", headers=admin_headers)
    assert response.json()["pii_redaction"] is True
    assert "INTERNAL-PREFIX" not in response.text


def test_unknown_team_is_404(client, admin_headers):
    response = client.get("/admin/teams/nobody", headers=admin_headers)
    assert response.status_code == 404 and response.json()["detail"]["error"]["type"] == "team_not_found"


def test_an_index_entry_without_a_record_is_skipped(client, admin_headers):
    async def add_ghost(app):
        await app.state.redis.sadd("team_config:__index__", "ghost")
        assert "ghost" in await app.state.team_store.all_team_ids()

    client.portal.call(add_ghost, client.app)
    response = client.get("/admin/teams", headers=admin_headers)
    assert response.status_code == 200 and "ghost" not in [t["team_id"] for t in response.json()]


def test_orgs_are_listed(client, admin_headers):
    orgs = client.get("/admin/orgs", headers=admin_headers).json()
    assert orgs and set(orgs[0]) == {"org_id", "rpm_cap", "tpm_cap", "budget_cap_usd", "budget_period"}


def test_meta_reports_the_settings_the_console_needs(client, admin_headers):
    meta = client.get("/admin/meta", headers=admin_headers).json()
    settings = get_gateway_settings()
    assert meta["providers"] == ["openai", "anthropic", "gemini", "ollama"]
    assert meta["canary"]["max_weight"] == settings.routing_canary_max_weight
    assert meta["canary"]["default_triggers"] == CanaryTriggers().model_dump()
    assert meta["shadow"]["max_rate"] == settings.shadow_max_rate
    assert meta["budget_warn_fraction"] == settings.budget_warn_fraction
    assert meta["grafana_url"] is None


def test_meta_lists_only_providers_with_a_key_and_passes_the_grafana_link(
    monkeypatch, fake_redis, admin_headers
):
    from fastapi.testclient import TestClient

    from app.main import create_app

    monkeypatch.delenv("GEMINI_API_KEY")
    monkeypatch.setenv("GRAFANA_URL", "https://grafana.example.internal")
    with TestClient(create_app(redis_client=fake_redis)) as client:
        meta = client.get("/admin/meta", headers=admin_headers).json()
    assert "gemini" not in meta["providers"]
    assert meta["grafana_url"] == "https://grafana.example.internal"


# -- a response model silently drops keys it does not declare ----------------------------------


def test_canary_response_models_declare_every_key_the_code_produces():
    totals = Totals(n=10, err=1, scored=5, bad=1, jscored=2, jbad=1)
    assert set(arm_summary(totals)) == set(ArmView.model_fields)
    for result in evaluate(CanaryTriggers(), totals, totals, judge_calibrated=True):
        assert set(result.as_dict()) == set(TriggerView.model_fields)


def test_shadow_report_models_declare_every_key_the_code_produces():
    pair = {
        "scores_primary": {"format": 1.0},
        "scores_candidate": {"format": 0.0},
        "latency_ms_primary": 100.0,
        "latency_ms_candidate": 150.0,
    }
    report = build_report([pair] * 40)
    assert set(report) | {"route", "candidate"} == set(ShadowReportView.model_fields)
    assert set(report["scorers"]["format"]) == set(ScorerReportView.model_fields)
    assert set(report["latency_ratio"]) == set(LatencyRatioView.model_fields)
