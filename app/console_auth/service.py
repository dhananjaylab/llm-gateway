"""
Sign-in, session use and sign-out, independent of the HTTP routes.

Every `recheck_seconds` the next request refreshes the sign-in with the provider, so that a disabled
account, a removed role or a new team shows up within minutes instead of at the next sign-in. If the
provider cannot be reached the session keeps working for `OUTAGE_GRACE_SECONDS`, then requests are
refused until it answers again.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import secrets
import time
from urllib.parse import SplitResult, urlsplit

from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import OctKey

from app.console_auth.oidc import GrantRejected, OidcClient, ProviderUnavailable, SignInError, Tokens
from app.console_auth.principal import role_and_teams
from app.console_auth.sessions import Session, SessionStore

logger = logging.getLogger("gateway.console.auth")

_REFRESH_TIMEOUT_SECONDS = 20  # less than the session store's lock, so two requests never refresh at once
OUTAGE_GRACE_SECONDS = 300
LOGIN_SECONDS = 600
_WAIT_STEPS, _WAIT_STEP_SECONDS = 50, 0.1


class NotSignedIn(Exception):
    pass


class SignInUnavailable(Exception):
    pass


class NoConsoleRole(Exception):
    pass


def _origin(parts: SplitResult) -> str:
    """As a browser writes the Origin header: lower-case host, no default port."""
    host = parts.hostname or ""
    host = f"[{host}]" if ":" in host else host
    default = {"http": 80, "https": 443}.get(parts.scheme)
    port = "" if parts.port in (None, default) else f":{parts.port}"
    return f"{parts.scheme}://{host}{port}"


def _random() -> str:
    return secrets.token_urlsafe(32)


class ConsoleAuth:
    def __init__(
        self,
        *,
        oidc: OidcClient,
        sessions: SessionStore,
        public_url: str,
        client_secret: str,
        recheck_seconds: float,
    ) -> None:
        self.oidc = oidc
        self.sessions = sessions
        self.recheck_seconds = recheck_seconds
        parts = urlsplit(public_url)
        self.origin = _origin(parts)
        self.secure_cookies = parts.scheme == "https"
        prefix = "__Host-" if self.secure_cookies else ""
        self.session_cookie = f"{prefix}console_session"
        self.login_cookie = f"{prefix}console_login"
        # Derived from the client secret, which every pod already shares.
        self._login_key = OctKey.import_key(
            hmac.new(client_secret.encode(), b"console-login-state", hashlib.sha256).digest()
        )

    # -- sign in ------------------------------------------------------------

    async def start_login(self, next_path: str) -> tuple[str, str]:
        """Returns (provider URL to redirect to, value for the short-lived sign-in cookie)."""
        state, nonce, verifier = _random(), _random(), _random()
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
        url = await self.oidc.authorization_url(state=state, nonce=nonce, code_challenge=challenge.decode())
        # Kept in a signed cookie rather than in Redis: this route needs no sign-in, so it must not be a
        # way to fill the database.
        cookie = jwt.encode(
            {"alg": "HS256"},
            {
                "state": state,
                "nonce": nonce,
                "verifier": verifier,
                "next": next_path,
                "exp": int(time.time()) + LOGIN_SECONDS,
            },
            self._login_key,
        )
        return url, cookie

    def open_login(self, cookie: str | None, state: str | None) -> dict | None:
        """The sign-in this browser started, if `state` matches it and it has not expired."""
        if not cookie or not state:
            return None
        try:
            login = jwt.decode(cookie, self._login_key, algorithms=["HS256"]).claims
        except (JoseError, ValueError, TypeError, KeyError):  # a malformed header raises more than one kind
            return None
        if login.get("exp", 0) < time.time():
            return None
        if not hmac.compare_digest(str(login.get("state", "")).encode(), state.encode()):
            return None
        return login

    async def complete_login(self, *, code: str, login: dict) -> tuple[str, Session]:
        tokens = await self.oidc.exchange_code(
            code=code, code_verifier=login["verifier"], nonce=login["nonce"]
        )
        if not tokens.refresh_token:
            # Without one a disabled account or a removed role would keep access until the session ends.
            raise SignInError("the provider issued no refresh token; enable refresh tokens for this client")
        claims = tokens.claims or {}
        role, teams = role_and_teams(claims, self.oidc.client_id)
        if role is None:
            await self.oidc.end_session(tokens.refresh_token)  # so they can try another account
            raise NoConsoleRole(claims.get("sub", "unknown"))
        name = claims.get("name") or claims.get("preferred_username") or claims["sub"]
        session = Session(
            sub=claims["sub"],
            name=str(name)[:200],
            role=role,
            teams=teams,
            refresh_token=tokens.refresh_token,
        )
        token = await self.sessions.create(session)
        logger.info("console sign-in sub=%s role=%s teams=%s", session.sub, role, ",".join(teams))
        return token, session

    # -- use ----------------------------------------------------------------

    async def authenticate(self, token: str | None, *, foreground: bool = True) -> Session:
        """`foreground=False` for the console's own timed refreshes: they do not keep a session alive."""
        session = await self.sessions.load(token) if token else None
        if session is None:
            raise NotSignedIn()
        if self._due(session):
            session = await self._recheck(token, session)
        if foreground:
            await self.sessions.touch(token, session)
        return session

    def _due(self, session: Session) -> bool:
        return self.sessions.clock() - session.checked_at >= self.recheck_seconds

    def _too_old(self, session: Session) -> bool:
        age = self.sessions.clock() - session.checked_at
        return age > self.recheck_seconds + OUTAGE_GRACE_SECONDS

    async def _recheck(self, token: str, session: Session) -> Session:
        if not await self.sessions.lock_check(token):
            # Another request is asking the provider right now.
            for _ in range(_WAIT_STEPS):
                if not self._too_old(session):
                    return session
                await asyncio.sleep(_WAIT_STEP_SECONDS)
                session = await self.sessions.load(token)
                if session is None:
                    raise NotSignedIn()
            raise SignInUnavailable()
        # Read it again: another request may have finished the check between our read and the lock, and a
        # provider that rotates refresh tokens refuses the old one.
        session = await self.sessions.load(token)
        if session is None:
            await self.sessions.unlock_check(token)
            raise NotSignedIn()
        if not self._due(session):
            await self.sessions.unlock_check(token)
            return session
        try:
            tokens = await self._refresh(session.refresh_token)
        except GrantRejected:
            await self._end(token)
            raise NotSignedIn() from None
        except SignInError as exc:
            # The lock stays for a few seconds, so a struggling provider is not asked on every request.
            await self.sessions.delay_check(token)
            logger.warning("could not re-check a console session: %s", exc)
            if self._too_old(session):
                raise SignInUnavailable() from None
            return session
        if tokens.claims is None:
            logger.warning("ending a console session: the provider returned no ID token on refresh")
            await self._end(token)
            raise NotSignedIn()
        role, teams = role_and_teams(tokens.claims, self.oidc.client_id)
        if role is None or tokens.claims["sub"] != session.sub:
            await self._end(token)
            raise NotSignedIn()
        session.role, session.teams = role, teams
        session.refresh_token = tokens.refresh_token
        session.checked_at = self.sessions.clock()
        await self.sessions.save(token, session)
        await self.sessions.unlock_check(token)
        return session

    async def _refresh(self, refresh_token: str) -> Tokens:
        try:
            async with asyncio.timeout(_REFRESH_TIMEOUT_SECONDS):
                return await self.oidc.refresh(refresh_token)
        except TimeoutError:
            raise ProviderUnavailable("the identity provider took too long") from None

    async def _end(self, token: str) -> None:
        await self.sessions.delete(token)
        await self.sessions.unlock_check(token)

    # -- sign out -----------------------------------------------------------

    async def sign_out(self, token: str | None) -> bool:
        """Removes the session here, then at the provider. Returns whether the provider confirmed."""
        session = await self.sessions.load(token) if token else None
        if token:
            await self.sessions.delete(token)
        if session is None:
            return False
        return await self.oidc.end_session(session.refresh_token)
