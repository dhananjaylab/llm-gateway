"""Phase 13b: what each role may read through /console/api, and the named trend queries."""

from __future__ import annotations

import re

import httpx
import pytest
from fastapi.testclient import TestClient

from app.observability.console_queries import QUERIES, RANGES, build_query, team_selector
from tests.unit.conftest import ADMIN_KEY
from tests.unit.console_fakes import PROMETHEUS_URL, PUBLIC_URL, FakeProvider, configure_console

ADMIN = {"X-Gateway-Admin-Key": ADMIN_KEY}
PUBLIC_PATHS = {"/console/api/auth/login", "/console/api/auth/callback", "/console/api/auth/logout"}
# The console reads these for a lead, scoped to their teams. Everything else under /console/api that is not
# a public path must refuse a lead: a route added to the console is operator-only until listed here.
LEAD_PATHS = {
    "/console/api/session",
    "/console/api/teams",
    "/console/api/teams/{team_id}",
    "/console/api/limits/{team_id}",
    "/console/api/budgets/{team_id}",
    "/console/api/cache/stats/{team_id}",
    "/console/api/audit",
    "/console/api/metrics",
    "/console/api/metrics/{name}",
}
TEAM_PATHS = sorted(p for p in LEAD_PATHS if "{team_id}" in p)


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider()


@pytest.fixture
def client(monkeypatch, fake_redis, provider):
    from app.main import create_app

    configure_console(monkeypatch, prometheus_url=PROMETHEUS_URL)
    app = create_app(redis_client=fake_redis, console_http_override=provider.http_client())
    with TestClient(app, base_url=PUBLIC_URL) as c:
        yield c


def sign_in(client, provider, user: str) -> None:
    login = client.get("/console/api/auth/login", follow_redirects=False)
    params = provider.authorize(user, login.headers["location"])
    done = client.get("/console/api/auth/callback", params=params, follow_redirects=False)
    assert done.headers["location"] == "/console/", done.headers["location"]


@pytest.fixture
def lead(client, provider):
    sign_in(client, provider, "lead")
    return client


@pytest.fixture
def operator(client, provider):
    sign_in(client, provider, "operator")
    return client


def paths(client, prefix: str) -> dict[str, set[str]]:
    schema = client.app.openapi()["paths"]
    return {p: set(ops) for p, ops in schema.items() if p.startswith(prefix)}


def concrete(path: str, team: str = "data-science") -> str:
    values = {
        "team_id": team,
        "tier_name": "tier-1-reasoning",
        "model_key": "anthropic:claude-haiku-4-5",
        "org_id": "default-org",
        "route": "tier-1-reasoning",
        "name": "team_spend",
    }
    return re.sub(r"\{(\w+)[^}]*\}", lambda m: values.get(m.group(1), "x"), path)


def error_type(response) -> str:
    return response.json()["detail"]["error"]["type"]


# -- the shape of the console API -------------------------------------------


def test_the_console_api_only_reads(client):
    writes = {
        path: methods - {"get"}
        for path, methods in paths(client, "/console/api").items()
        if methods - {"get"}
    }
    assert writes == {"/console/api/auth/logout": {"post"}}


def test_every_console_route_needs_a_session(client):
    for path in paths(client, "/console/api"):
        if path not in PUBLIC_PATHS:
            response = client.get(concrete(path))
            assert response.status_code == 401 and error_type(response) == "not_signed_in", path


def test_the_admin_key_is_not_a_console_session(client):
    assert client.get("/console/api/teams", headers=ADMIN).status_code == 401


@pytest.mark.parametrize("user", ["operator", "lead"])
def test_a_console_session_does_not_open_the_admin_api(client, provider, user):
    sign_in(client, provider, user)
    checked = 0
    for path, methods in paths(client, "/admin").items():
        for method in methods:
            response = client.request(
                method.upper(), concrete(path), json={}, headers={"X-Console-Request": "1"}
            )
            assert response.status_code == 401, (method, path, response.status_code)
            checked += 1
    assert checked > 30


def test_scripts_still_use_the_admin_key(client):
    assert client.get("/admin/teams", headers=ADMIN).status_code == 200


# -- operator ----------------------------------------------------------------


def test_the_console_shows_the_same_figures_as_the_admin_api(operator):
    compared = 0
    for path in paths(operator, "/console/api"):
        if path in PUBLIC_PATHS or path == "/console/api/session" or path.startswith("/console/api/metrics"):
            continue
        url = concrete(path)
        console = operator.get(url)
        admin = operator.get(url.replace("/console/api", "/admin"), headers=ADMIN)
        assert console.status_code == admin.status_code, (path, console.text, admin.text)
        assert console.status_code < 500 or path.startswith("/console/api/routing/canaries"), path
        if console.status_code == 200:
            assert console.json() == admin.json(), path
            compared += 1
    assert compared >= 18


def test_no_secret_reaches_the_browser(operator):
    for url in ("/console/api/teams", "/console/api/teams/data-science"):
        text = operator.get(url).text
        assert "api_key_hash" not in text and "sha256:" not in text and "system_prompt_prefix" not in text


# -- team lead ---------------------------------------------------------------


def test_a_lead_is_refused_everything_that_is_not_listed_for_leads(lead):
    refused = [p for p in paths(lead, "/console/api") if p not in PUBLIC_PATHS | LEAD_PATHS]
    assert len(refused) >= 16
    for path in refused:
        response = lead.get(concrete(path))
        assert response.status_code == 403 and error_type(response) == "operator_only", path


def test_a_lead_lists_and_reads_only_their_own_teams(lead):
    assert [t["team_id"] for t in lead.get("/console/api/teams").json()] == ["data-science"]
    for path in TEAM_PATHS:
        assert lead.get(concrete(path)).status_code == 200, path


@pytest.mark.parametrize("team", ["product-eng", "no-such-team", "Data-Science", "data-science.", "%2e%2e"])
@pytest.mark.parametrize("path", TEAM_PATHS)
def test_a_lead_is_refused_other_teams_without_learning_whether_they_exist(lead, path, team):
    response = lead.get(concrete(path, team))
    assert response.status_code == 403 and error_type(response) == "not_your_team", response.text


def test_an_operator_is_told_when_a_team_does_not_exist(operator):
    assert operator.get("/console/api/teams/no-such-team").status_code == 404


def seed_history(client) -> None:
    for team, cap in (("data-science", 700), ("product-eng", 800)):
        assert client.patch(f"/admin/budgets/{team}", headers=ADMIN, json={"budget_cap_usd": cap}).is_success
    chain = client.get("/admin/tiers/tier-2-fast", headers=ADMIN).json()["chain"]
    assert client.patch("/admin/tiers/tier-2-fast", headers=ADMIN, json={"chain": chain}).is_success

    async def tier_change_under_a_teams_name():
        # Tier, pricing, org and canary changes keep their own subject in `team_id`.
        await client.app.state.audit_log.record(
            actor="admin", action="patch_tier", team_id="data-science", before={}, after={}
        )

    client.portal.call(tier_change_under_a_teams_name)


def test_a_leads_history_has_only_their_teams_changes(lead):
    seed_history(lead)
    entries = lead.get("/console/api/audit").json()
    assert [(e["action"], e["team_id"]) for e in entries] == [("patch_budget", "data-science")]


def test_the_limit_counts_the_entries_a_lead_may_see(lead):
    seed_history(lead)  # the newest entries are all ones this lead may not see
    assert len(lead.get("/console/api/audit", params={"limit": 1}).json()) == 1


def test_an_operator_sees_all_history(operator):
    seed_history(operator)
    entries = operator.get("/console/api/audit").json()
    assert {e["team_id"] for e in entries} == {"data-science", "product-eng", "tier-2-fast"}


@pytest.mark.parametrize("limit", [0, 501])
def test_the_history_limit_is_bounded(operator, limit):
    assert operator.get("/console/api/audit", params={"limit": limit}).status_code == 422


# -- trends: the queries ------------------------------------------------------


def test_every_template_is_filled_completely():
    for name in QUERIES:
        for range_name in RANGES:
            assert "$" not in build_query(name, range_name, ["data-science"]), name


def test_team_queries_are_always_filtered_by_team():
    for name, query in QUERIES.items():
        assert ("team_id" in query.template) == query.team_scoped, name
        if query.team_scoped:
            assert 'team_id=~"a|b"' in build_query(name, "1h", ["a", "b"]), name
            assert 'team_id!=""' in build_query(name, "1h", None), name


def test_the_rate_window_is_at_least_five_minutes():
    assert "[300s]" in build_query("team_requests", "1h", None)
    assert "[900s]" in build_query("team_requests", "24h", None)


def test_a_dot_in_a_team_id_matches_only_a_dot():
    assert team_selector(["a.b"]) == 'team_id=~"a[.]b"'


@pytest.mark.parametrize("ids", [[], ['a"}'], ["a|b"], [".*"], ["a\n"], ["ok", "a}or up{"], [""]])
def test_anything_but_a_team_id_is_refused_by_the_query_builder(ids):
    with pytest.raises(ValueError):
        team_selector(ids)


# -- trends: the routes -------------------------------------------------------


def test_a_lead_is_offered_team_queries_only(lead):
    offered = lead.get("/console/api/metrics").json()
    assert offered and all(m["by_team"] for m in offered)
    assert {m["name"] for m in offered} == {n for n, q in QUERIES.items() if q.team_scoped}


def test_trends_come_back_as_points_without_nan(operator, provider):
    body = operator.get("/console/api/metrics/team_spend", params={"range": "6h"}).json()
    assert body == {
        "name": "team_spend",
        "unit": "usd",
        "range": "6h",
        "step_seconds": 300,
        "series": [{"labels": {"team_id": "data-science"}, "points": [[1000.0, 1.5], [1060.0, None]]}],
    }
    sent = provider.prometheus_queries[-1]
    assert sent["query"] == build_query("team_spend", "6h", None) and sent["step"] == "300s"
    assert float(sent["end"]) - float(sent["start"]) == pytest.approx(21600, abs=0.01)


def test_a_leads_query_is_limited_to_their_teams(lead, provider):
    for name, query in QUERIES.items():
        if query.team_scoped:
            assert lead.get(f"/console/api/metrics/{name}").status_code == 200
            assert 'team_id=~"data-science"' in provider.prometheus_queries[-1]["query"], name


def test_a_lead_cannot_ask_about_another_team_or_the_gateway(lead, provider):
    for url in (
        "/console/api/metrics/team_spend?team=product-eng",
        "/console/api/metrics/team_spend?team=.*",
        "/console/api/metrics/link_attempts",
        "/console/api/metrics/circuit_state",
    ):
        assert lead.get(url).status_code == 403, url
    assert provider.prometheus_queries == []


def test_a_lead_with_no_team_gets_nothing_and_nothing_is_asked(client, provider):
    provider.users["lead"]["groups"] = []
    sign_in(client, provider, "lead")
    response = client.get("/console/api/metrics/team_spend")
    assert response.status_code == 200 and response.json()["series"] == []
    assert client.get("/console/api/teams").json() == []
    assert client.get("/console/api/audit").json() == []
    assert provider.prometheus_queries == []


@pytest.mark.parametrize(
    ("url", "status"),
    [
        ("/console/api/metrics/up", 404),
        ("/console/api/metrics/team_spend?range=2h", 422),
        ("/console/api/metrics/team_spend?team=a%22%7D", 422),
        ("/console/api/metrics/link_attempts?team=data-science", 422),
    ],
)
def test_there_is_no_way_to_send_a_query_of_your_own(operator, provider, url, status):
    assert operator.get(url).status_code == status
    assert operator.get("/console/api/metrics/team_spend?query=up").status_code == 200
    assert provider.prometheus_queries[-1]["query"] == build_query("team_spend", "24h", None)


@pytest.mark.parametrize(
    "reply",
    [
        httpx.ConnectError("no route"),
        httpx.Response(500, text="boom"),
        httpx.Response(200, json={"status": "error", "error": "parse error at char 7"}),
        httpx.Response(200, json=[]),
        httpx.Response(200, json={"status": "success", "data": {}}),
    ],
    ids=["down", "500", "error", "not-an-object", "no-result"],
)
def test_a_prometheus_problem_is_a_502_without_details(operator, provider, reply):
    provider.prometheus_reply = reply
    response = operator.get("/console/api/metrics/team_spend")
    assert response.status_code == 502 and error_type(response) == "trends_unavailable"
    assert "parse error" not in response.text and "boom" not in response.text


def test_without_prometheus_trends_say_so(monkeypatch, fake_redis, provider):
    from app.main import create_app

    configure_console(monkeypatch)
    app = create_app(redis_client=fake_redis, console_http_override=provider.http_client())
    with TestClient(app, base_url=PUBLIC_URL) as client:
        sign_in(client, provider, "operator")
        assert client.get("/console/api/session").json()["trends_available"] is False
        response = client.get("/console/api/metrics/team_spend")
        assert response.status_code == 503 and error_type(response) == "trends_not_configured"
