"""
The gateway as an OpenID Connect client.

The browser never sees a token. joserfc checks the ID token's signature against the provider's published
keys; the claim checks OpenID Connect asks for (exact issuer, audience, authorized party, expiry, nonce)
are spelled out in `_check_claims`.

When the gateway cannot reach the provider at the address browsers use (docker compose, a cluster), set
`internal_url`: server-to-server calls go there, while the browser redirect and the token's issuer keep
the public address.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import logging
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet

logger = logging.getLogger("gateway.console.auth")

SIGNING_ALGORITHMS = ["RS256", "PS256", "ES256"]  # never "none", never a shared-secret algorithm
_CLOCK_SKEW_SECONDS = 60
_METADATA_TTL_SECONDS = 3600.0
_KEY_REFETCH_MIN_SECONDS = 30.0


class SignInError(Exception):
    """The provider refused us, or sent something that does not check out."""


class ProviderUnavailable(SignInError):
    """The provider did not answer usefully: network error or a 5xx."""


class GrantRejected(SignInError):
    """The code or refresh token is no longer good (signed out, disabled, expired)."""


@dataclass(frozen=True)
class ProviderMetadata:
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    end_session_endpoint: str | None


@dataclass(frozen=True)
class Tokens:
    claims: dict | None  # the checked ID token; None if a refresh returned none
    refresh_token: str | None


class OidcClient:
    def __init__(
        self,
        *,
        issuer: str,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        http: httpx.AsyncClient,
        internal_url: str | None = None,
    ) -> None:
        self.issuer = issuer
        self.client_id = client_id
        self._client_secret = client_secret
        self.redirect_uri = redirect_uri
        self._internal_url = internal_url.rstrip("/") if internal_url else None
        self._http = http
        self._metadata: ProviderMetadata | None = None
        self._metadata_at = 0.0
        self._keys: tuple[set[str], KeySet] | None = None
        self._keys_at = 0.0

    # -- discovery and keys -------------------------------------------------

    def _server_side(self, url: str) -> str:
        """The address this process should use for a URL the provider advertises."""
        base = self.issuer.rstrip("/")
        if self._internal_url and url.startswith(base + "/"):
            return self._internal_url + url[len(base) :]
        return url

    async def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        try:
            response = await self._http.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(f"{type(exc).__name__} calling the identity provider") from exc
        if response.status_code >= 500:
            raise ProviderUnavailable(f"identity provider answered {response.status_code}")
        return response

    async def _get_json(self, url: str) -> dict:
        response = await self._request("GET", url)
        try:
            body = response.json() if response.status_code == 200 else None
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise ProviderUnavailable(f"no usable document at {url} (status {response.status_code})")
        return body

    async def metadata(self) -> ProviderMetadata:
        if self._metadata and time.monotonic() - self._metadata_at < _METADATA_TTL_SECONDS:
            return self._metadata
        base = self._internal_url or self.issuer.rstrip("/")
        doc = await self._get_json(f"{base}/.well-known/openid-configuration")
        if doc.get("issuer") != self.issuer:
            raise SignInError(f"discovery names issuer {doc.get('issuer')!r}, expected {self.issuer!r}")
        try:
            self._metadata = ProviderMetadata(
                authorization_endpoint=doc["authorization_endpoint"],
                token_endpoint=doc["token_endpoint"],
                jwks_uri=doc["jwks_uri"],
                end_session_endpoint=doc.get("end_session_endpoint"),
            )
        except KeyError as exc:
            raise SignInError(f"discovery document lacks {exc}") from exc
        self._metadata_at = time.monotonic()
        return self._metadata

    async def _key_set(self, kid: str | None) -> KeySet:
        """Cached signing keys; fetched again when a token names a key we do not have (key rotation)."""
        if self._keys:
            known, key_set = self._keys
            if kid in known or time.monotonic() - self._keys_at < _KEY_REFETCH_MIN_SECONDS:
                return key_set
        doc = await self._get_json(self._server_side((await self.metadata()).jwks_uri))
        keys = [k for k in doc.get("keys", []) if isinstance(k, dict) and k.get("use", "sig") == "sig"]
        try:
            key_set = KeySet.import_key_set({"keys": keys})
        except (JoseError, ValueError, KeyError) as exc:
            raise SignInError("the provider's key set could not be read") from exc
        self._keys = ({k.get("kid") for k in keys}, key_set)
        self._keys_at = time.monotonic()
        return key_set

    # -- the flow -----------------------------------------------------------

    async def authorization_url(self, *, state: str, nonce: str, code_challenge: str) -> str:
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self.client_id,
                "redirect_uri": self.redirect_uri,
                "scope": "openid profile",
                "state": state,
                "nonce": nonce,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
            }
        )
        endpoint = (await self.metadata()).authorization_endpoint
        return f"{endpoint}{'&' if '?' in endpoint else '?'}{query}"

    async def _token_request(self, form: dict) -> dict:
        endpoint = self._server_side((await self.metadata()).token_endpoint)
        form = {**form, "client_id": self.client_id, "client_secret": self._client_secret}
        response = await self._request("POST", endpoint, data=form)
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise ProviderUnavailable("the token endpoint did not answer with JSON")
        if response.status_code != 200:
            error = body.get("error")
            if error == "invalid_grant":
                raise GrantRejected("invalid_grant")
            # The error code only: the description can echo parts of the request.
            raise SignInError(f"token endpoint refused the request: {error!r}")
        return body

    async def exchange_code(self, *, code: str, code_verifier: str, nonce: str) -> Tokens:
        body = await self._token_request(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.redirect_uri,
                "code_verifier": code_verifier,
            }
        )
        if not isinstance(body.get("id_token"), str):
            raise SignInError("no ID token in the token response")
        claims = await self.check_id_token(body["id_token"], nonce=nonce)
        return Tokens(claims=claims, refresh_token=body.get("refresh_token"))

    async def refresh(self, refresh_token: str) -> Tokens:
        body = await self._token_request({"grant_type": "refresh_token", "refresh_token": refresh_token})
        claims = None
        if isinstance(body.get("id_token"), str):
            claims = await self.check_id_token(body["id_token"], nonce=None)
        return Tokens(claims=claims, refresh_token=body.get("refresh_token") or refresh_token)

    async def end_session(self, refresh_token: str) -> bool:
        """End the provider's session from here (Keycloak accepts the refresh token). Best effort."""
        try:
            endpoint = (await self.metadata()).end_session_endpoint
            if not endpoint:
                return False
            response = await self._request(
                "POST",
                self._server_side(endpoint),
                data={
                    "client_id": self.client_id,
                    "client_secret": self._client_secret,
                    "refresh_token": refresh_token,
                },
            )
        except SignInError as exc:
            logger.warning("could not end the identity provider session: %s", exc)
            return False
        return response.status_code in (200, 204)

    # -- ID token -----------------------------------------------------------

    async def check_id_token(self, raw: str, *, nonce: str | None) -> dict:
        try:
            header = json.loads(base64.urlsafe_b64decode(raw.split(".")[0] + "=="))
            kid = header.get("kid")
        except (ValueError, binascii.Error, AttributeError) as exc:
            raise SignInError("the ID token is not a JWT") from exc
        key_set = await self._key_set(kid)
        try:
            claims = jwt.decode(raw, key_set, algorithms=SIGNING_ALGORITHMS).claims
        except (JoseError, ValueError) as exc:
            raise SignInError(f"the ID token failed verification: {type(exc).__name__}") from exc
        self._check_claims(claims, nonce=nonce)
        return claims

    def _check_claims(self, claims: dict, *, nonce: str | None) -> None:
        def refuse(what: str) -> None:
            raise SignInError(f"the ID token's {what} is not acceptable")

        if claims.get("iss") != self.issuer:  # a list or anything else never equals the string
            refuse("issuer")
        audience = claims.get("aud")
        audience = [audience] if isinstance(audience, str) else audience
        if not isinstance(audience, list) or self.client_id not in audience:
            refuse("audience")
        authorized = claims.get("azp")
        if (authorized is None and len(audience) > 1) or authorized not in (None, self.client_id):
            refuse("authorized party")
        now = time.time()
        expires, issued = claims.get("exp"), claims.get("iat")
        if not isinstance(expires, int | float) or expires <= now - _CLOCK_SKEW_SECONDS:
            refuse("expiry")
        if not isinstance(issued, int | float) or issued > now + _CLOCK_SKEW_SECONDS:
            refuse("issue time")
        if not isinstance(claims.get("sub"), str) or not claims["sub"]:
            refuse("subject")
        if nonce is not None:
            sent = claims.get("nonce")
            if not isinstance(sent, str) or not hmac.compare_digest(sent.encode(), nonce.encode()):
                refuse("nonce")
