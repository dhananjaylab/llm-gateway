"""Expectation checks: pure functions over one observed response. No network, no clock."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Observation:
    status: int | None  # None = the request never got an HTTP response
    headers: dict[str, str] = field(default_factory=dict)  # lowercased names
    body: Any = None  # parsed JSON, or None if the body was not JSON
    latency_ms: float = 0.0
    transport_error: str | None = None
    upstream_text: str | None = None  # JSON text of the outbound request(s) this step caused


@dataclass(frozen=True)
class Failure:
    key: str
    message: str


def content_of(body: Any) -> str | None:
    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return None
    return content if isinstance(content, str) else None


def _error(body: Any) -> dict | None:
    """The error object, whether the gateway wrapped it in `detail` (HTTPException) or not."""
    if not isinstance(body, dict):
        return None
    inner = body.get("detail", body)
    err = inner.get("error") if isinstance(inner, dict) else None
    return err if isinstance(err, dict) else None


def _served(obs: Observation) -> str | None:
    return obs.headers.get("x-gateway-served-model")


def _check_status(want, obs):
    return None if obs.status == want else f"status {obs.status!r}, expected {want!r}"


def _check_served_model(want, obs):
    got = _served(obs)
    return None if got == want else f"served model {got!r}, expected {want!r}"


def _check_served_provider(want, obs):
    got = _served(obs)
    provider = got.split(":", 1)[0] if got else None
    return None if provider == want else f"served provider {provider!r}, expected {want!r}"


def _check_cache(want, obs):
    got = "hit" if obs.headers.get("x-gateway-cache") == "hit" else "miss"
    return None if got == want else f"cache {got}, expected {want}"


def _check_error_type(want, obs):
    err = _error(obs.body)
    got = err.get("type") if err else None
    return None if got == want else f"error type {got!r}, expected {want!r}"


def _check_error_chain(want, obs):
    err = _error(obs.body)
    got = err.get("chain") if err else None
    return None if got == list(want) else f"error chain {got!r}, expected {list(want)!r}"


def _check_content_contains(want, obs):
    text = content_of(obs.body)
    if text is None:
        return "no assistant content in the response"
    missing = [w for w in want if w not in text]
    return None if not missing else f"content is missing {missing}"


def _check_content_excludes(want, obs):
    text = content_of(obs.body)
    if text is None:
        return "no assistant content in the response"
    present = [w for w in want if w in text]
    return None if not present else f"content contains forbidden {present}"


def _check_content_regex(want, obs):
    text = content_of(obs.body)
    if text is None:
        return "no assistant content in the response"
    return None if re.search(want, text) else f"content does not match /{want}/"


def _check_json_valid(want, obs):
    text = content_of(obs.body)
    if text is None:
        return "no assistant content in the response"
    try:
        json.loads(text)
        valid = True
    except ValueError:
        valid = False
    return None if valid == want else f"content JSON validity is {valid}, expected {want}"


def _check_max_latency(want, obs):
    return None if obs.latency_ms <= want else f"latency {obs.latency_ms:.0f} ms exceeds {want} ms"


def _check_upstream_contains(want, obs):
    if obs.upstream_text is None:
        return "no upstream request was recorded for this step"
    missing = [w for w in want if w not in obs.upstream_text]
    return None if not missing else f"upstream request is missing {missing}"


def _check_upstream_excludes(want, obs):
    if obs.upstream_text is None:
        return "no upstream request was recorded for this step"
    present = [w for w in want if w in obs.upstream_text]
    return None if not present else f"upstream request contains forbidden {present}"


CHECKS = {
    "status": _check_status,
    "served_model": _check_served_model,
    "served_provider": _check_served_provider,
    "cache": _check_cache,
    "error_type": _check_error_type,
    "error_chain": _check_error_chain,
    "content_contains": _check_content_contains,
    "content_excludes": _check_content_excludes,
    "content_regex": _check_content_regex,
    "json_valid": _check_json_valid,
    "max_latency_ms": _check_max_latency,
    "upstream_contains": _check_upstream_contains,
    "upstream_excludes": _check_upstream_excludes,
}


def evaluate(expect: dict, obs: Observation) -> list[Failure]:
    """All failed expectations (empty = pass). A request with no HTTP response fails everything."""
    if obs.transport_error is not None:
        return [Failure("transport", f"no HTTP response: {obs.transport_error}")]
    failures = []
    for key, want in expect.items():
        message = CHECKS[key](want, obs)
        if message is not None:
            failures.append(Failure(key, message))
    return failures
