"""
Phase 10a: the shutdown-timing invariants that live in the Dockerfile and
settings, where a casual edit could silently break graceful drain.

The clean SSE abort at DRAIN_TIMEOUT_SECONDS only works if uvicorn's own hard
cancel (--timeout-graceful-shutdown) fires LATER. If someone shortens the
uvicorn timeout, uvicorn tears sockets before the gateway can finish them.
"""

from __future__ import annotations

import re
from pathlib import Path

from app.core.config import GatewaySettings

_ROOT = Path(__file__).resolve().parents[2]
_DOCKERFILE = (_ROOT / "Dockerfile").read_text()


def _env(name: str) -> float:
    match = re.search(rf"\b{name}=(\d+(?:\.\d+)?)", _DOCKERFILE)
    assert match, f"Dockerfile must set {name}"
    return float(match.group(1))


def test_uvicorn_hard_timeout_is_longer_than_the_drain_timeout():
    drain = _env("DRAIN_TIMEOUT_SECONDS")
    uvicorn_timeout = _env("UVICORN_GRACEFUL_SHUTDOWN_SECONDS")
    assert uvicorn_timeout >= drain + 5, (
        f"uvicorn's --timeout-graceful-shutdown ({uvicorn_timeout}s) must exceed the drain "
        f"timeout ({drain}s) by a margin, or uvicorn kills streams before the clean abort"
    )


def test_dockerfile_default_matches_the_settings_default():
    assert _env("DRAIN_TIMEOUT_SECONDS") == GatewaySettings().drain_timeout_seconds


def test_cmd_passes_the_graceful_timeout_flags_and_execs_uvicorn():
    cmd = re.search(r"^CMD (.+)$", _DOCKERFILE, re.MULTILINE).group(1)
    assert "exec uvicorn" in cmd, "exec is required so SIGTERM reaches uvicorn, not a wrapper shell"
    assert "--timeout-graceful-shutdown ${UVICORN_GRACEFUL_SHUTDOWN_SECONDS}" in cmd
    assert "--timeout-keep-alive ${UVICORN_KEEP_ALIVE_SECONDS}" in cmd


def test_stopsignal_is_sigterm():
    assert re.search(r"^STOPSIGNAL SIGTERM$", _DOCKERFILE, re.MULTILINE)


def test_healthcheck_stays_on_readyz_for_compose_gating():
    assert "http://localhost:8000/readyz" in _DOCKERFILE


def test_env_example_documents_every_lifecycle_setting():
    text = (_ROOT / ".env.example").read_text()
    for name in (
        "DRAIN_TIMEOUT_SECONDS",
        "DRAIN_BACKGROUND_TIMEOUT_SECONDS",
        "LISTENER_BACKOFF_BASE_SECONDS",
        "LISTENER_BACKOFF_MAX_SECONDS",
    ):
        assert re.search(rf"^{name}=", text, re.MULTILINE), f".env.example is missing {name}"
