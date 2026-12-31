"""
Phase 13a: serve the admin console's static files at /console.

The files are public in the sense that anyone who can reach the gateway can load them; they contain no
data and no secrets. Everything the console shows comes from the admin API, which checks credentials.

Any path that is not a file gets index.html, so a bookmarked console screen loads. A missing asset is a
404 instead: answering a request for a script with an HTML page only hides the mistake.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException, status
from fastapi.responses import FileResponse

# A request ending in one of these is for a file. Anything else is a console screen, including ids with
# dots in them such as a model name ("openai:gpt-5.6-sol").
_ASSET_SUFFIXES = frozenset(
    {".css", ".gif", ".ico", ".jpg", ".js", ".json", ".map", ".png", ".svg", ".txt", ".webmanifest", ".woff2"}
)


def _not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, detail="Not Found")


def build_console_router(directory: str | Path) -> APIRouter:
    root = Path(directory).resolve()
    index = root / "index.html"
    router = APIRouter(include_in_schema=False)

    def serve(path: str) -> FileResponse:
        # /console/api is kept for the sign-in phase; a screen must never answer for it.
        if path == "api" or path.startswith("api/") or len(path) > 1024:
            raise _not_found()
        try:
            target = (root / path).resolve()
            # resolve() has followed any "..", absolute path or symlink, so this is the real location.
            if not target.is_relative_to(root):
                raise _not_found()
            found = target.is_file()
        except (OSError, ValueError):  # name too long, embedded NUL
            raise _not_found() from None

        if not found:
            if path.startswith("assets/") or Path(path).suffix.lower() in _ASSET_SUFFIXES:
                raise _not_found()
            target = index
            if not target.is_file():
                raise _not_found()
        # Built files under assets/ carry a content hash in their name. index.html points at them, so it
        # must be revalidated or a release would not be picked up.
        hashed = target.parent != root and target.is_relative_to(root / "assets")
        cache = "public, max-age=31536000, immutable" if hashed else "no-cache"
        return FileResponse(target, headers={"Cache-Control": cache})

    @router.get("/console")
    async def console_root() -> FileResponse:
        return serve("")

    @router.get("/console/{path:path}")
    async def console_path(path: str) -> FileResponse:
        return serve(path)

    return router
