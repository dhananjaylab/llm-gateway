"""Phase 13b: sign-in, sessions and sign-out, against a fake OpenID Connect provider."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from joserfc import jwt
from joserfc.jwk import OctKey, RSAKey
from redis.exceptions import RedisError

from app.console_auth.principal import role_and_teams
from app.console_auth.service import _origin
from app.core import config as config_module
from tests.unit.console_fakes import (
    CLIENT_ID,
    ISSUER,
    OTHER_KEY,
    PUBLIC_URL,
    FakeProvider,
    configure_console,
)

SESSION, LOGIN = "console_session", "console_login"
LOGOUT = "/console/api/auth/logout"
FROM_CONSOLE = {"X-Console-Request": "1"}


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider()


@contextmanager
def running(fake_redis, provider, base_url: str = PUBLIC_URL):
    from app.main import create_app

    app = create_app(redis_client=fake_redis, console_http_override=provider.http_client())
    with TestClient(app, base_url=base_url) as client:
        yield client


@pytest.fixture
def client(monkeypatch, fake_redis, provider):
    configure_console(monkeypatch)
    with running(fake_redis, provider) as c:
        yield c


def start(client, next_path: str | None = None):
    params = {"next": next_path} if next_path is not None else {}
    response = client.get("/console/api/auth/login", params=params, follow_redirects=False)
    assert response.status_code == 303, response.text
    return response


def finish(client, params: dict):
    return client.get("/console/api/auth/callback", params=params, follow_redirects=False)


def sign_in(client, provider, user: str = "operator", next_path: str | None = None):
    location = start(client, next_path).headers["location"]
    return finish(client, provider.authorize(user, location))


def outcome(response) -> str | None:
    assert response.status_code == 303
    return parse_qs(urlsplit(response.headers["location"]).query).get("signin", [None])[0]


def session_status(client) -> int:
    return client.get("/console/api/session").status_code


def set_cookie_header(response, name: str) -> str:
    return next(h for h in response.headers.get_list("set-cookie") if h.startswith(f"{name}=")).lower()


def redis_call(client, method, *args):
    async def call():
        return await getattr(client.app.state.redis, method)(*args)

    return client.portal.call(call)


def session_key(client) -> str:
    return "console:session:" + hashlib.sha256(client.cookies[SESSION].encode()).hexdigest()


class Clock:
    """Moves the session store's idea of time."""

    def __init__(self, client) -> None:
        self.now = time.time()
        client.app.state.console_auth.sessions.clock = lambda: self.now


# -- roles ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("roles", "groups", "expected"),
    [
        (["operator"], ["/teams/a"], ("operator", [])),
        (["operator", "team-lead"], [], ("operator", [])),
        (["team-lead"], ["/teams/b", "/teams/a", "/teams/a"], ("team_lead", ["a", "b"])),
        (["team-lead"], ["/other/a", "teams/a", "/teams/", "/teams/a/b"], ("team_lead", [])),
        (["team-lead"], ['/teams/a"}', "/teams/a|b", "/teams/.*"], ("team_lead", [])),
        ([], ["/teams/a"], (None, [])),
        (["admin"], ["/teams/a"], (None, [])),
    ],
)
def test_role_and_teams_come_from_client_roles_and_groups(roles, groups, expected):
    claims = {"resource_access": {CLIENT_ID: {"roles": roles}}, "groups": groups}
    assert role_and_teams(claims, CLIENT_ID) == expected


@pytest.mark.parametrize(
    "claims",
    [
        {},
        {"realm_access": {"roles": ["operator"]}},  # a realm role is not a client role
        {"resource_access": {"another-client": {"roles": ["operator"]}}},
        {"resource_access": {CLIENT_ID: {"roles": "operator"}}},
        {"resource_access": ["operator"]},
    ],
)
def test_roles_from_anywhere_else_are_ignored(claims):
    assert role_and_teams(claims, CLIENT_ID) == (None, [])


# -- configuration ----------------------------------------------------------


def test_without_an_issuer_there_are_no_sign_in_routes(fake_redis, provider):
    with running(fake_redis, provider) as client:
        for path in ("/console/api/session", "/console/api/auth/login", "/console/api/teams"):
            assert client.get(path).status_code == 404, path


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"CONSOLE_PUBLIC_URL": ""}, "also needs"),
        ({"CONSOLE_OIDC_CLIENT_SECRET": ""}, "also needs"),
        ({"CONSOLE_PUBLIC_URL": "http://gateway.example.com"}, "https"),
        ({"CONSOLE_OIDC_ISSUER": "http://sso.example.com/realms/x"}, "https"),
        ({"CONSOLE_PUBLIC_URL": "gateway.example.com"}, "https"),
        ({"CONSOLE_PUBLIC_URL": "https://gateway.example.com/llm"}, "without a path"),
    ],
)
def test_an_incomplete_or_plaintext_setup_stops_at_startup(monkeypatch, env, message):
    configure_console(monkeypatch)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    config_module.reset_gateway_settings_cache()
    with pytest.raises(ValueError, match=message):
        config_module.get_gateway_settings()


# -- signing in -------------------------------------------------------------


def test_an_operator_signs_in(client, provider):
    response = sign_in(client, provider, "operator")
    assert response.status_code == 303 and response.headers["location"] == "/console/"
    me = client.get("/console/api/session")
    assert me.status_code == 200
    assert me.json() | {"expires_at": 0} == {
        "name": "Olivia Operator",
        "role": "operator",
        "teams": [],
        "expires_at": 0,
        "trends_available": False,
        "budget_warn_fraction": 0.8,
        "grafana_url": None,
    }
    assert me.headers["cache-control"] == "no-store"


def test_a_team_lead_signs_in_with_their_teams(client, provider):
    sign_in(client, provider, "lead")
    me = client.get("/console/api/session").json()
    assert (me["role"], me["teams"]) == ("team_lead", ["data-science"])


def test_the_session_cookie_cannot_be_read_by_scripts_or_sent_cross_site(client, provider):
    login = start(client)
    cookie = set_cookie_header(login, LOGIN)
    assert "httponly" in cookie and "samesite=lax" in cookie  # it must return from the provider
    done = finish(client, provider.authorize("operator", login.headers["location"]))
    cookie = set_cookie_header(done, SESSION)
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/" in cookie
    assert "secure" not in cookie  # plain http is only accepted on localhost
    assert LOGIN not in client.cookies


def test_over_https_the_cookies_are_secure_and_host_prefixed(monkeypatch, fake_redis, provider):
    configure_console(monkeypatch, "https://gateway.test")
    with running(fake_redis, provider, "https://gateway.test") as client:
        done = sign_in(client, provider)
        cookie = set_cookie_header(done, "__Host-console_session")
        assert "secure" in cookie and "path=/" in cookie and "domain=" not in cookie
        assert session_status(client) == 200
        out = client.post(LOGOUT, headers=FROM_CONSOLE)
        assert "secure" in set_cookie_header(out, "__Host-console_session")
        assert session_status(client) == 401


def test_redis_holds_a_digest_of_the_cookie_and_never_the_cookie(client, provider):
    sign_in(client, provider)
    keys = redis_call(client, "keys", "console:*")
    assert keys == [session_key(client)]
    assert client.cookies[SESSION] not in redis_call(client, "get", keys[0])


def test_starting_a_sign_in_writes_nothing_to_redis(client):
    for _ in range(3):
        start(client)
    assert redis_call(client, "keys", "console:*") == []


@pytest.mark.parametrize(
    ("next_path", "lands_on"),
    [
        ("/console/teams/data-science?range=7d", "/console/teams/data-science?range=7d"),
        ("https://evil.example/", "/console/"),
        ("//evil.example/", "/console/"),
        ("/console.evil.example", "/console/"),
        ("/console/\r\nSet-Cookie: a=b", "/console/"),
        ("/admin/teams", "/console/"),
        ("/console/" + "a" * 600, "/console/"),
        ("/console/../admin/teams", "/console/"),
        ("/console/%2E%2e/admin", "/console/"),
    ],
)
def test_next_only_ever_leads_to_a_console_page(client, provider, next_path, lands_on):
    assert sign_in(client, provider, next_path=next_path).headers["location"] == lands_on


def test_an_account_without_a_role_gets_no_session(client, provider):
    response = sign_in(client, provider, "visitor")
    assert outcome(response) == "no_role"
    assert SESSION not in client.cookies and redis_call(client, "keys", "console:*") == []
    assert len(provider.ended) == 1  # so they can try another account


# -- a callback that must not work -----------------------------------------


def test_a_callback_without_the_sign_in_cookie_is_refused(client, provider):
    params = provider.authorize("operator", start(client).headers["location"])
    client.cookies.clear()
    assert outcome(finish(client, params)) == "expired"
    assert session_status(client) == 401


def test_another_browsers_callback_is_refused(client, provider):
    """Login CSRF: an attacker's code and state, delivered to a victim who started their own sign-in."""
    attacker = provider.authorize("operator", start(client).headers["location"])
    client.cookies.clear()
    start(client)
    assert outcome(finish(client, attacker)) == "expired"


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"state": "x"}, "expired"),
        ({"state": None}, "expired"),
        ({"code": None}, "failed"),
        ({"code": "never-issued"}, "failed"),
        ({"iss": "https://evil.example/realms/x"}, "failed"),
        ({"error": "access_denied"}, "refused"),
    ],
)
def test_a_tampered_callback_is_refused(client, provider, change, reason):
    params = provider.authorize("operator", start(client).headers["location"]) | change
    response = finish(client, {k: v for k, v in params.items() if v is not None})
    assert outcome(response) == reason
    assert session_status(client) == 401


def test_a_forged_sign_in_cookie_is_refused(client, provider):
    params = provider.authorize("operator", start(client).headers["location"])
    forged = jwt.encode(
        {"alg": "HS256"},
        {"state": params["state"], "nonce": "n", "verifier": "v", "next": "/console/", "exp": 2**40},
        OctKey.import_key("k" * 32),
    )
    client.cookies.clear()
    client.cookies.set(LOGIN, forged)
    assert outcome(finish(client, params)) == "expired"


@pytest.mark.parametrize("header", [{"alg": "HS256", "crit": 1}, {"alg": ["HS256"]}, [1], 1])
def test_a_malformed_sign_in_cookie_is_refused_not_crashed_on(client, provider, header):
    params = provider.authorize("operator", start(client).headers["location"])
    part = base64.urlsafe_b64encode(json.dumps(header).encode()).rstrip(b"=").decode()
    client.cookies.clear()
    client.cookies.set(LOGIN, f"{part}.e30.x")
    assert outcome(finish(client, params)) == "expired"


def test_the_sign_in_cookie_expires(client, provider, monkeypatch):
    params = provider.authorize("operator", start(client).headers["location"])
    later = time.time() + 601
    monkeypatch.setattr("app.console_auth.service.time.time", lambda: later)
    assert outcome(finish(client, params)) == "expired"


def test_a_code_cannot_be_used_twice(client, provider):
    login = start(client)
    params = provider.authorize("operator", login.headers["location"])
    cookie = client.cookies[LOGIN]
    assert outcome(finish(client, params)) is None
    client.cookies.clear()
    client.cookies.set(LOGIN, cookie)
    assert outcome(finish(client, params)) == "failed"


def test_the_code_is_useless_without_the_pkce_verifier(client, provider):
    params = provider.authorize("operator", start(client).headers["location"])
    provider._codes[params["code"]]["code_challenge"] = "someone-elses-challenge"
    assert outcome(finish(client, params)) == "failed"


@pytest.mark.parametrize(
    "overrides",
    [
        {"iss": "https://evil.example/realms/llm-gateway"},
        {"iss": [ISSUER]},
        {"aud": "another-client", "azp": None},
        {"azp": "another-client"},
        {"aud": [CLIENT_ID, "another-client"], "azp": None},
        {"exp": 1},
        {"exp": None},
        {"iat": 2**40},
        {"sub": ""},
        {"nonce": "not-the-one-we-sent"},
        {"nonce": None},
    ],
    ids=lambda o: json.dumps(o)[:60],
)
def test_an_id_token_with_a_wrong_claim_is_refused(client, provider, overrides):
    params = provider.authorize("operator", start(client).headers["location"])
    provider.claim_overrides = overrides
    assert outcome(finish(client, params)) == "failed"
    assert session_status(client) == 401


def test_an_id_token_signed_with_another_key_is_refused(client, provider):
    provider.key = OTHER_KEY
    assert outcome(sign_in(client, provider)) == "failed"


@pytest.mark.parametrize("algorithm", ["HS256", "none"])
def test_an_id_token_with_an_unsafe_algorithm_is_refused(client, provider, algorithm):
    def part(data):
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()

    def token(user, nonce):
        now = int(time.time())
        claims = {"iss": ISSUER, "aud": CLIENT_ID, "sub": "s", "iat": now, "exp": now + 60, "nonce": nonce}
        claims["resource_access"] = {CLIENT_ID: {"roles": ["operator"]}}
        return f"{part({'alg': algorithm, 'kid': 'key-1'})}.{part(claims)}.{part('sig')}"

    provider.id_token = token
    assert outcome(sign_in(client, provider)) == "failed"


def test_a_shared_secret_signature_is_refused_even_with_a_published_key(client, provider):
    """HS256 would let anyone who can read the key set sign their own ID token."""
    provider.key = provider.published_key = OctKey.generate_key(256, {"kid": "shared", "use": "sig"})
    provider.algorithm = "HS256"
    assert outcome(sign_in(client, provider)) == "failed"


def test_a_rotated_signing_key_is_picked_up(client, provider, monkeypatch):
    sign_in(client, provider)
    provider.key = provider.published_key = RSAKey.generate_key(2048, {"kid": "key-2"}, private=True)
    monkeypatch.setattr("app.console_auth.oidc._KEY_REFETCH_MIN_SECONDS", 0.0)
    assert outcome(sign_in(client, provider)) is None


def test_discovery_for_another_issuer_is_refused(monkeypatch, fake_redis, provider):
    configure_console(monkeypatch)
    monkeypatch.setenv("CONSOLE_OIDC_ISSUER", ISSUER + "/")
    config_module.reset_gateway_settings_cache()
    with running(fake_redis, provider) as client:
        response = client.get("/console/api/auth/login", follow_redirects=False)
        assert outcome(response) == "unavailable"


def test_with_the_provider_down_sign_in_says_so(client, provider):
    provider.down = True
    assert outcome(client.get("/console/api/auth/login", follow_redirects=False)) == "unavailable"


def test_server_calls_can_use_an_internal_address(monkeypatch, fake_redis, provider):
    configure_console(monkeypatch)
    monkeypatch.setenv("CONSOLE_OIDC_INTERNAL_URL", "http://keycloak.internal:8080/realms/llm-gateway")
    config_module.reset_gateway_settings_cache()
    with running(fake_redis, provider) as client:
        login = start(client)
        assert login.headers["location"].startswith(ISSUER)  # the browser keeps the public address
        assert outcome(finish(client, provider.authorize("operator", login.headers["location"]))) is None
    assert set(provider.hosts) == {"keycloak.internal"}


def test_without_a_refresh_token_there_is_no_session(client, provider):
    """Without one, disabling the account would change nothing until the session ended."""
    provider.issue_refresh_tokens = False
    assert outcome(sign_in(client, provider)) == "failed"
    assert redis_call(client, "keys", "console:*") == []


def test_signing_in_again_ends_the_previous_session(client, provider):
    sign_in(client, provider, "operator")
    first = session_key(client)
    sign_in(client, provider, "lead")
    assert redis_call(client, "exists", first) == 0
    assert client.get("/console/api/session").json()["role"] == "team_lead"


# -- how long a session lasts ----------------------------------------------


def test_a_made_up_cookie_is_not_a_session(client):
    client.cookies.set(SESSION, "a" * 43)
    assert session_status(client) == 401


def test_idle_sessions_expire_and_timed_polls_do_not_keep_them_alive(client, provider):
    sign_in(client, provider)
    key = session_key(client)
    assert 1790 <= redis_call(client, "ttl", key) <= 1800
    redis_call(client, "expire", key, 100)
    assert client.get("/console/api/session", headers={"X-Console-Background": "1"}).status_code == 200
    assert redis_call(client, "ttl", key) <= 100
    assert session_status(client) == 200
    assert redis_call(client, "ttl", key) > 1700
    redis_call(client, "delete", key)  # what Redis does when the time is up
    assert session_status(client) == 401


def test_a_session_ends_eight_hours_after_sign_in_however_busy(client, provider):
    clock = Clock(client)
    sign_in(client, provider)
    key = session_key(client)
    clock.now += 28800 - 60
    assert session_status(client) == 200
    assert redis_call(client, "ttl", key) <= 60
    clock.now += 61
    assert session_status(client) == 401
    assert redis_call(client, "exists", key) == 0


# -- re-checking with the provider ------------------------------------------


def test_the_provider_is_asked_again_only_after_five_minutes(client, provider):
    clock = Clock(client)
    sign_in(client, provider)
    clock.now += 299
    assert session_status(client) == 200 and provider.refreshes == 0
    clock.now += 2
    assert session_status(client) == 200 and session_status(client) == 200
    assert provider.refreshes == 1
    clock.now += 301
    assert session_status(client) == 200 and provider.refreshes == 2  # the rotated token was kept


def test_a_disabled_account_is_signed_out(client, provider):
    clock = Clock(client)
    sign_in(client, provider, "lead")
    provider.disabled.add("lead")
    clock.now += 301
    assert session_status(client) == 401
    assert redis_call(client, "keys", "console:*") == []


def test_a_removed_role_signs_the_person_out(client, provider):
    clock = Clock(client)
    sign_in(client, provider, "lead")
    provider.users["lead"]["roles"] = []
    clock.now += 301
    assert session_status(client) == 401


def test_new_teams_and_roles_arrive_without_signing_in_again(client, provider):
    clock = Clock(client)
    sign_in(client, provider, "lead")
    provider.users["lead"]["groups"] = ["/teams/product-eng"]
    clock.now += 301
    assert client.get("/console/api/session").json()["teams"] == ["product-eng"]
    assert client.get("/console/api/teams/data-science").status_code == 403


def test_a_refreshed_token_for_someone_else_ends_the_session(client, provider):
    clock = Clock(client)
    sign_in(client, provider, "lead")
    provider.users["lead"]["sub"] = "sub-other"
    clock.now += 301
    assert session_status(client) == 401


def test_a_refresh_that_confirms_nothing_ends_the_session(client, provider):
    clock = Clock(client)
    sign_in(client, provider)
    provider.id_token_on_refresh = False
    clock.now += 301
    assert session_status(client) == 401


def test_a_request_that_read_the_session_before_a_recheck_does_not_use_the_old_token(client, provider):
    """The provider rotates refresh tokens: presenting the old one again would sign the person out."""
    clock = Clock(client)
    sign_in(client, provider)
    store = client.app.state.console_auth.sessions
    stale = client.portal.call(store.load, client.cookies[SESSION])
    clock.now += 301
    assert session_status(client) == 200 and provider.refreshes == 1

    async def late_request():
        return await client.app.state.console_auth._recheck(client.cookies[SESSION], stale)

    assert client.portal.call(late_request).role == "operator"
    assert provider.refreshes == 1 and session_status(client) == 200


def test_signing_out_during_a_recheck_does_not_bring_the_session_back(client, provider, monkeypatch):
    clock = Clock(client)
    sign_in(client, provider)
    store = client.app.state.console_auth.sessions
    refresh = client.app.state.console_auth.oidc.refresh
    token = client.cookies[SESSION]

    async def signed_out_meanwhile(refresh_token):
        await store.delete(token)
        return await refresh(refresh_token)

    monkeypatch.setattr(client.app.state.console_auth.oidc, "refresh", signed_out_meanwhile)
    clock.now += 301
    session_status(client)
    assert redis_call(client, "keys", "console:session:*") == []


def test_a_provider_that_hangs_counts_as_unreachable(client, provider, monkeypatch):
    async def hang(refresh_token):
        await asyncio.sleep(5)

    clock = Clock(client)
    sign_in(client, provider)
    monkeypatch.setattr("app.console_auth.service._REFRESH_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(client.app.state.console_auth.oidc, "refresh", hang)
    clock.now += 301
    assert session_status(client) == 200  # inside the grace period
    lock = session_key(client).replace("console:session:", "console:session-check:")
    assert 0 < redis_call(client, "ttl", lock) <= 10  # asked again in a few seconds, not on every request


def test_when_redis_is_down_the_console_says_so(client, provider, monkeypatch):
    sign_in(client, provider)
    login = start(client)
    params = provider.authorize("operator", login.headers["location"])

    async def down(*args, **kwargs):
        raise RedisError("down")

    for method in ("load", "create"):
        monkeypatch.setattr(client.app.state.console_auth.sessions, method, down)
    response = client.get("/console/api/session")
    assert (
        response.status_code == 503 and response.json()["detail"]["error"]["type"] == "sessions_unavailable"
    )
    assert client.post(LOGOUT, headers=FROM_CONSOLE).status_code == 503
    assert outcome(finish(client, params)) == "unavailable"


@pytest.mark.parametrize(
    ("public_url", "origin"),
    [
        ("https://Gateway.Example.com:443", "https://gateway.example.com"),
        ("https://gateway.example.com:8443", "https://gateway.example.com:8443"),
        ("http://[::1]:8000", "http://[::1]:8000"),
    ],
)
def test_the_origin_is_compared_as_a_browser_writes_it(public_url, origin):
    assert _origin(urlsplit(public_url)) == origin


def test_a_short_provider_outage_is_tolerated_and_a_long_one_is_not(client, provider):
    clock = Clock(client)
    sign_in(client, provider)
    provider.down = True
    clock.now += 301
    assert session_status(client) == 200
    clock.now += 300
    response = client.get("/console/api/session")
    assert response.status_code == 503
    assert response.json()["detail"]["error"]["type"] == "sign_in_unavailable"
    provider.down = False
    redis_call(client, "delete", *redis_call(client, "keys", "console:session-check:*"))
    assert session_status(client) == 200  # the session itself was kept


def test_while_one_request_rechecks_the_others_do_not_ask_too(client, provider, monkeypatch):
    clock = Clock(client)
    sign_in(client, provider)
    lock = session_key(client).replace("console:session:", "console:session-check:")
    redis_call(client, "set", lock, "1")
    clock.now += 301
    assert session_status(client) == 200 and provider.refreshes == 0
    # past the grace period nobody may carry on with the old answer
    monkeypatch.setattr("app.console_auth.service._WAIT_STEPS", 2)
    clock.now += 300
    assert session_status(client) == 503


# -- signing out -------------------------------------------------------------


def test_sign_out_ends_the_session_here_and_at_the_provider(client, provider):
    sign_in(client, provider)
    stolen = client.cookies[SESSION]
    response = client.post(LOGOUT, headers=FROM_CONSOLE | {"Origin": PUBLIC_URL})
    assert response.json() == {"signed_out": True, "provider_session_ended": True}
    assert len(provider.ended) == 1 and SESSION not in client.cookies
    client.cookies.set(SESSION, stolen)
    assert session_status(client) == 401


def test_sign_out_still_works_when_the_provider_is_down(client, provider):
    sign_in(client, provider)
    provider.down = True
    response = client.post(LOGOUT, headers=FROM_CONSOLE)
    assert response.json() == {"signed_out": True, "provider_session_ended": False}
    assert session_status(client) == 401


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Console-Request": "true"},
        {"X-Console-Request": "1", "Origin": "https://evil.example"},
        {"X-Console-Request": "1", "Origin": "null"},
        {"X-Console-Request": "1", "Origin": "http://localhost:3000"},
    ],
)
def test_a_write_that_did_not_come_from_the_console_is_rejected(client, provider, headers):
    sign_in(client, provider)
    response = client.post(LOGOUT, headers=headers)
    assert response.status_code == 403
    assert response.json()["detail"]["error"]["type"] == "cross_site_request"
    assert session_status(client) == 200 and provider.ended == []
