"""
Phase 13a: response headers for the admin API and the console.

Pure ASGI (like LifecycleMiddleware) so streaming responses are passed through untouched; it only edits
the headers of /admin and /console responses, error responses included. /v1 is not affected.
"""

from __future__ import annotations

from starlette.datastructures import MutableHeaders

CONSOLE_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; "
    "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
)
_CONSOLE_HEADERS = {
    "Content-Security-Policy": CONSOLE_CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}
# Phase 13b: these carry the same data as /admin, plus session cookies.
_CONSOLE_API_HEADERS = {**_CONSOLE_HEADERS, "Cache-Control": "no-store"}
# Admin responses carry team, budget and audit data: no browser or proxy should keep a copy.
_ADMIN_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def _headers_for(path: str) -> dict[str, str] | None:
    if path == "/admin" or path.startswith("/admin/"):
        return _ADMIN_HEADERS
    if path.startswith("/console/api/"):
        return _CONSOLE_API_HEADERS
    if path == "/console" or path.startswith("/console/"):
        return _CONSOLE_HEADERS
    return None


class SecurityHeadersMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        extra = _headers_for(scope.get("path", "")) if scope["type"] == "http" else None
        if extra is None:
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in extra.items():
                    headers[name] = value
            await send(message)

        await self.app(scope, receive, send_with_headers)
