"""
Test doubles for the console: an OpenID Connect provider and a Prometheus, both behind one
`httpx.MockTransport` that is handed to the app as its outbound client.
"""

from __future__ import annotations

import base64
import hashlib
import itertools
import time
from urllib.parse import parse_qs, urlsplit

import httpx
from joserfc import jwt
from joserfc.jwk import RSAKey

from app.core import config as config_module

ISSUER = "http://localhost:8080/realms/llm-gateway"
CLIENT_ID = "gateway-console"
CLIENT_SECRET = "test-console-client-secret"
PUBLIC_URL = "http://localhost:8000"
PROMETHEUS_URL = "http://prometheus.test:9090"

# Generated once: 2048-bit key generation is the slow part of these tests.
SIGNING_KEY = RSAKey.generate_key(2048, {"kid": "key-1", "use": "sig"}, private=True)
OTHER_KEY = RSAKey.generate_key(2048, {"kid": "key-1", "use": "sig"}, private=True)


def configure_console(monkeypatch, public_url: str = PUBLIC_URL, prometheus_url: str | None = None) -> None:
    monkeypatch.setenv("CONSOLE_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("CONSOLE_OIDC_CLIENT_SECRET", CLIENT_SECRET)
    monkeypatch.setenv("CONSOLE_PUBLIC_URL", public_url)
    if prometheus_url:
        monkeypatch.setenv("CONSOLE_PROMETHEUS_URL", prometheus_url)
    config_module.reset_gateway_settings_cache()


class FakeProvider:
    def __init__(self) -> None:
        self.users = {
            "operator": {"sub": "sub-op", "name": "Olivia Operator", "roles": ["operator"], "groups": []},
            "lead": {
                "sub": "sub-lead",
                "name": "Lee Lead",
                "roles": ["team-lead"],
                "groups": ["/teams/data-science"],
            },
            "visitor": {"sub": "sub-visitor", "name": "Vic Visitor", "roles": [], "groups": []},
        }
        self.key = SIGNING_KEY  # signs tokens
        self.published_key = SIGNING_KEY  # served from the JWKS
        self.claim_overrides: dict = {}
        self.down = False
        self.algorithm = "RS256"
        self.issue_refresh_tokens = True
        self.id_token_on_refresh = True
        self.disabled: set[str] = set()
        self.refreshes = 0
        self.ended: list[str] = []  # refresh tokens whose provider session was ended
        self.hosts: list[str] = []  # where the gateway sent its provider calls
        self.prometheus_queries: list[dict] = []
        self.prometheus_reply: httpx.Response | Exception | None = None
        self._codes: dict[str, dict] = {}
        self._refresh: dict[str, str] = {}  # refresh token -> user
        self._ids = itertools.count(1)

    def http_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    # -- the browser's half -------------------------------------------------

    def authorize(self, user: str, location: str) -> dict:
        """What the provider's login page does: returns the callback's query parameters."""
        sent = {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}
        assert location.startswith(f"{ISSUER}/auth?")
        assert sent["client_id"] == CLIENT_ID and sent["response_type"] == "code"
        assert sent["redirect_uri"] == f"{PUBLIC_URL}/console/api/auth/callback" or sent[
            "redirect_uri"
        ].startswith("https://")
        assert sent["code_challenge_method"] == "S256"
        code = f"code-{next(self._ids)}"
        self._codes[code] = {"user": user, **sent}
        return {"code": code, "state": sent["state"], "iss": ISSUER}

    # -- the gateway's half -------------------------------------------------

    def id_token(self, user: str, nonce: str | None) -> str:
        person = self.users[user]
        now = int(time.time())
        claims = {
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "azp": CLIENT_ID,
            "sub": person["sub"],
            "name": person["name"],
            "iat": now,
            "exp": now + 300,
            "resource_access": {CLIENT_ID: {"roles": person["roles"]}},
            "groups": person["groups"],
        }
        if nonce is not None:
            claims["nonce"] = nonce
        claims.update(self.claim_overrides)
        claims = {k: v for k, v in claims.items() if v is not None}
        return jwt.encode(
            {"alg": self.algorithm, "kid": self.key.kid}, claims, self.key, algorithms=[self.algorithm]
        )

    def _tokens(self, user: str, nonce: str | None) -> httpx.Response:
        body = {}
        refreshing = nonce is None
        if self.id_token_on_refresh or not refreshing:
            body["id_token"] = self.id_token(user, nonce)
        if self.issue_refresh_tokens:
            body["refresh_token"] = f"refresh-{next(self._ids)}"
            self._refresh[body["refresh_token"]] = user
        return httpx.Response(200, json=body)

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "prometheus.test":
            return self._prometheus(request)
        self.hosts.append(request.url.host)
        if self.down:
            raise httpx.ConnectError("provider is down", request=request)
        path = request.url.path.removeprefix("/realms/llm-gateway")
        if path == "/.well-known/openid-configuration":
            return httpx.Response(
                200,
                json={
                    "issuer": ISSUER,
                    "authorization_endpoint": f"{ISSUER}/auth",
                    "token_endpoint": f"{ISSUER}/token",
                    "jwks_uri": f"{ISSUER}/certs",
                    "end_session_endpoint": f"{ISSUER}/logout",
                },
            )
        if path == "/certs":
            return httpx.Response(200, json={"keys": [self.published_key.as_dict(private=False)]})
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if form.get("client_secret") != CLIENT_SECRET:
            return httpx.Response(401, json={"error": "unauthorized_client"})
        if path == "/logout":
            self.ended.append(form["refresh_token"])
            self._refresh.pop(form["refresh_token"], None)
            return httpx.Response(204)
        assert path == "/token"
        if form["grant_type"] == "authorization_code":
            issued = self._codes.pop(form["code"], None)  # a code works once
            if issued is None:
                return httpx.Response(400, json={"error": "invalid_grant"})
            digest = hashlib.sha256(form["code_verifier"].encode()).digest()
            if base64.urlsafe_b64encode(digest).rstrip(b"=").decode() != issued["code_challenge"]:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return self._tokens(issued["user"], issued["nonce"])
        user = self._refresh.pop(form["refresh_token"], None)  # rotated: works once
        if user is None or user in self.disabled:
            return httpx.Response(400, json={"error": "invalid_grant"})
        self.refreshes += 1
        return self._tokens(user, None)

    def _prometheus(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        self.prometheus_queries.append(params)
        if isinstance(self.prometheus_reply, Exception):
            raise self.prometheus_reply
        if self.prometheus_reply is not None:
            return self.prometheus_reply
        result = [{"metric": {"team_id": "data-science"}, "values": [[1000, "1.5"], [1060, "NaN"]]}]
        return httpx.Response(200, json={"status": "success", "data": {"result": result}})
