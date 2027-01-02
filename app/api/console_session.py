"""
Phase 13b: sign-in routes, and the dependencies every other console route uses.

  GET  /console/api/auth/login      send the browser to the identity provider
  GET  /console/api/auth/callback   come back from it
  POST /console/api/auth/logout     end the session (needs X-Console-Request: 1)
  GET  /console/api/session         who is signed in

The session cookie is HttpOnly and SameSite=Strict (and Secure with the __Host- prefix over https).
Anything that changes state must also send `X-Console-Request: 1` from the console's own origin.
"""

from __future__ import annotations

import logging
import re

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel
from redis.exceptions import RedisError

from app.console_auth.oidc import ProviderUnavailable, SignInError
from app.console_auth.principal import OPERATOR, is_team_id
from app.console_auth.service import (
    LOGIN_SECONDS,
    ConsoleAuth,
    NoConsoleRole,
    NotSignedIn,
    SignInUnavailable,
)
from app.console_auth.sessions import Session
from app.core.config import get_gateway_settings

logger = logging.getLogger("gateway.console.auth")

router = APIRouter(prefix="/console/api", tags=["console"])

# A local console path only, so the sign-in cannot be used to send someone elsewhere.
_NEXT_PATH = re.compile(r"/console(?:[/?#][A-Za-z0-9_./:?=&%#-]*)?")


def _error(code: int, kind: str, message: str) -> HTTPException:
    return HTTPException(code, detail={"error": {"type": kind, "message": message}})


def _store_down(exc: RedisError) -> HTTPException:
    logger.error("console session store unavailable: %s", type(exc).__name__)
    return _error(
        status.HTTP_503_SERVICE_UNAVAILABLE, "sessions_unavailable", "The session store cannot be reached."
    )


def _auth(request: Request) -> ConsoleAuth:
    return request.app.state.console_auth


async def current_session(
    request: Request,
    x_console_background: str | None = Header(default=None, alias="X-Console-Background"),
) -> Session:
    auth = _auth(request)
    try:
        return await auth.authenticate(
            request.cookies.get(auth.session_cookie), foreground=x_console_background != "1"
        )
    except NotSignedIn:
        raise _error(status.HTTP_401_UNAUTHORIZED, "not_signed_in", "Sign in to continue.") from None
    except SignInUnavailable:
        raise _error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "sign_in_unavailable",
            "The identity provider cannot be reached, so this session cannot be re-checked.",
        ) from None
    except RedisError as exc:
        raise _store_down(exc) from None


async def require_operator(session: Session = Depends(current_session)) -> Session:
    if session.role != OPERATOR:
        raise _error(status.HTTP_403_FORBIDDEN, "operator_only", "This needs the operator role.")
    return session


def check_team_access(session: Session, team_id: str) -> None:
    """The same answer whether or not the team exists, so a lead learns nothing about other teams."""
    if session.role != OPERATOR and team_id not in session.teams:
        raise _error(status.HTTP_403_FORBIDDEN, "not_your_team", "You do not have access to this team.")


async def team_reader(team_id: str, session: Session = Depends(current_session)) -> Session:
    if not is_team_id(team_id) and session.role != OPERATOR:
        raise _error(status.HTTP_403_FORBIDDEN, "not_your_team", "You do not have access to this team.")
    check_team_access(session, team_id)
    return session


def require_console_request(
    request: Request,
    x_console_request: str | None = Header(default=None, alias="X-Console-Request"),
) -> None:
    """For anything that changes state. Another site cannot add a custom header without our consent."""
    origin = request.headers.get("origin")
    if x_console_request != "1" or (origin is not None and origin != _auth(request).origin):
        raise _error(
            status.HTTP_403_FORBIDDEN, "cross_site_request", "This request did not come from the console."
        )


def _set_cookie(response, auth: ConsoleAuth, name: str, value: str, *, samesite: str, max_age: int) -> None:
    response.set_cookie(
        name,
        value,
        max_age=max_age,
        path="/",
        secure=auth.secure_cookies,
        httponly=True,
        samesite=samesite,
    )


def _clear_cookie(response, auth: ConsoleAuth, name: str) -> None:
    response.delete_cookie(name, path="/", secure=auth.secure_cookies, httponly=True)


def _back(auth: ConsoleAuth, reason: str) -> RedirectResponse:
    """Back to the console with one of a fixed set of reasons. Nothing from the request is echoed."""
    response = RedirectResponse(f"/console/?signin={reason}", status_code=status.HTTP_303_SEE_OTHER)
    _clear_cookie(response, auth, auth.login_cookie)
    return response


@router.get("/auth/login")
async def login(request: Request, next_path: str = Query(default="/console/", alias="next")):
    auth = _auth(request)
    # ".." would let a browser resolve the address to somewhere outside /console.
    if (
        not _NEXT_PATH.fullmatch(next_path)
        or ".." in next_path
        or "%2e" in next_path.lower()
        or (len(next_path) > 512)
    ):
        next_path = "/console/"
    try:
        url, cookie = await auth.start_login(next_path)
    except SignInError as exc:
        logger.error("console sign-in could not start: %s", exc)
        return _back(auth, "unavailable")
    response = RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)
    # Lax, not Strict: it has to come back with the redirect from the provider.
    _set_cookie(response, auth, auth.login_cookie, cookie, samesite="lax", max_age=LOGIN_SECONDS)
    return response


@router.get("/auth/callback")
async def callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    iss: str | None = None,
):
    auth = _auth(request)
    started = auth.open_login(request.cookies.get(auth.login_cookie), state)
    if started is None:
        return _back(auth, "expired")
    if error is not None:
        return _back(auth, "refused")
    if not code or (iss is not None and iss != auth.oidc.issuer):
        return _back(auth, "failed")
    try:
        token, _session = await auth.complete_login(code=code, login=started)
        previous = request.cookies.get(auth.session_cookie)
        if previous:
            await auth.sessions.delete(previous)
    except NoConsoleRole as exc:
        logger.warning("console sign-in refused: sub=%s has no console role", exc)
        return _back(auth, "no_role")
    except ProviderUnavailable as exc:
        logger.error("console sign-in failed: %s", exc)
        return _back(auth, "unavailable")
    except SignInError as exc:
        logger.error("console sign-in failed: %s", exc)
        return _back(auth, "failed")
    except RedisError as exc:
        logger.error("console sign-in failed: session store unavailable (%s)", type(exc).__name__)
        return _back(auth, "unavailable")
    response = RedirectResponse(started["next"], status_code=status.HTTP_303_SEE_OTHER)
    _set_cookie(
        response,
        auth,
        auth.session_cookie,
        token,
        samesite="strict",
        max_age=auth.sessions.max_seconds,
    )
    _clear_cookie(response, auth, auth.login_cookie)
    return response


class SignedOut(BaseModel):
    signed_out: bool
    provider_session_ended: bool


@router.post("/auth/logout", response_model=SignedOut, dependencies=[Depends(require_console_request)])
async def logout(request: Request):
    auth = _auth(request)
    try:
        ended = await auth.sign_out(request.cookies.get(auth.session_cookie))
    except RedisError as exc:
        raise _store_down(exc) from None  # do not claim a sign-out that did not happen
    response = JSONResponse(SignedOut(signed_out=True, provider_session_ended=ended).model_dump())
    _clear_cookie(response, auth, auth.session_cookie)
    return response


class SessionView(BaseModel):
    name: str
    role: str  # "operator" | "team_lead"
    teams: list[str]  # a team lead's teams; empty for an operator, who sees all
    expires_at: float  # the sign-in ends then, however busy
    trends_available: bool
    budget_warn_fraction: float
    grafana_url: str | None


@router.get("/session", response_model=SessionView)
async def whoami(request: Request, session: Session = Depends(current_session)) -> SessionView:
    settings = get_gateway_settings()
    return SessionView(
        name=session.name,
        role=session.role,
        teams=session.teams,
        expires_at=_auth(request).sessions.expires_at(session),
        trends_available=bool(settings.console_prometheus_url),
        budget_warn_fraction=settings.budget_warn_fraction,
        grafana_url=settings.grafana_url if session.role == OPERATOR else None,
    )
