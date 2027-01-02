"""
Phase 13b: the trend queries the console may run. There is no way to send PromQL of your own.

A query is a fixed template. The gateway fills in three things and nothing else:
  $SEL     the team filter, built from validated team ids
  $STEP    the distance between points
  $WINDOW  the averaging window for rates (at least five minutes)

`increase(...[$STEP])` queries add up: each point covers the step that ends at it.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass

import httpx

from app.console_auth.principal import is_team_id

# name -> (how far back, seconds between points)
RANGES = {
    "1h": (3600, 60),
    "6h": (21600, 300),
    "24h": (86400, 900),
    "7d": (604800, 3600),
    "30d": (2592000, 86400),
}
_MIN_RATE_WINDOW_SECONDS = 300


@dataclass(frozen=True)
class NamedQuery:
    template: str
    unit: str
    team_scoped: bool  # True: a team lead may run it, limited to their teams. False: operators only.


def _team(template: str, unit: str) -> NamedQuery:
    return NamedQuery(template, unit, True)


def _gateway(template: str, unit: str) -> NamedQuery:
    return NamedQuery(template, unit, False)


QUERIES: dict[str, NamedQuery] = {
    "team_spend": _team("sum by (team_id) (increase(gen_ai_cost_usd_total{$SEL}[$STEP]))", "usd"),
    "team_spend_by_model": _team(
        "sum by (team_id, provider, model) (increase(gen_ai_cost_usd_total{$SEL}[$STEP]))", "usd"
    ),
    "team_tokens": _team(
        "sum by (team_id, type) (increase(gen_ai_token_usage_total{$SEL}[$STEP]))", "tokens"
    ),
    "team_requests": _team(
        "sum by (team_id, status) (rate(gen_ai_requests_total{$SEL}[$WINDOW]))", "per_second"
    ),
    "team_latency_p95": _team(
        "histogram_quantile(0.95, sum by (team_id, le) "
        '(rate(gen_ai_team_request_duration_seconds_bucket{$SEL,status="200"}[$WINDOW])))',
        "seconds",
    ),
    "team_rate_limited": _team(
        "sum by (team_id, limit_type) (increase(gen_ai_rate_limit_applied_total{$SEL}[$STEP]))", "count"
    ),
    "team_budget_blocked": _team(
        "sum by (team_id) (increase(gen_ai_budget_applied_total{$SEL}[$STEP]))", "count"
    ),
    "team_cache": _team(
        "sum by (team_id, layer) (increase(gen_ai_cache_requests_total{$SEL}[$STEP]))", "count"
    ),
    "link_attempts": _gateway(
        "sum by (route, provider, model, outcome) (rate(gen_ai_provider_attempts_total[$WINDOW]))",
        "per_second",
    ),
    "link_latency_p95": _gateway(
        "histogram_quantile(0.95, sum by (provider, model, le) "
        '(rate(gen_ai_provider_attempt_duration_seconds_bucket{outcome="success"}[$WINDOW])))',
        "seconds",
    ),
    # The worst state seen during each step (2 = open), so a short opening is not stepped over.
    "circuit_state": _gateway(
        "max by (provider, model) (max_over_time(gen_ai_circuit_breaker_state[$STEP]))", "state"
    ),
    "fallbacks": _gateway(
        "sum by (primary_provider, fallback_provider) (increase(gen_ai_fallback_events_total[$STEP]))",
        "count",
    ),
}


class TrendsUnavailable(Exception):
    pass


def team_selector(team_ids: list[str] | None) -> str:
    """None: every team. A list: exactly those (the caller handles the empty list)."""
    if team_ids is None:
        return 'team_id!=""'
    if not team_ids or not all(is_team_id(t) for t in team_ids):
        raise ValueError("a team filter needs at least one valid team id")
    # "." is the only accepted character that means something in a regular expression.
    return 'team_id=~"' + "|".join(t.replace(".", "[.]") for t in team_ids) + '"'


def build_query(name: str, range_name: str, team_ids: list[str] | None) -> str:
    query = QUERIES[name]
    _, step = RANGES[range_name]
    text = query.template.replace("$STEP", f"{step}s")
    text = text.replace("$WINDOW", f"{max(step, _MIN_RATE_WINDOW_SECONDS)}s")
    return text.replace("$SEL", team_selector(team_ids)) if query.team_scoped else text


def _number(value: str) -> float | None:
    number = float(value)
    return number if math.isfinite(number) else None  # NaN and Inf are not valid JSON


async def run_query(
    http: httpx.AsyncClient, base_url: str, name: str, range_name: str, team_ids: list[str] | None
) -> list[dict]:
    duration, step = RANGES[range_name]
    end = time.time()
    try:
        response = await http.get(
            f"{base_url.rstrip('/')}/api/v1/query_range",
            params={
                "query": build_query(name, range_name, team_ids),
                "start": f"{end - duration:.3f}",
                "end": f"{end:.3f}",
                "step": f"{step}s",
            },
        )
        body = response.json()
        if response.status_code != 200 or body.get("status") != "success":
            raise TrendsUnavailable(f"Prometheus answered {response.status_code}: {body.get('error')}")
        return [
            {
                "labels": series.get("metric", {}),
                "points": [[float(t), _number(v)] for t, v in series.get("values", [])],
            }
            for series in body["data"]["result"]
        ]
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise TrendsUnavailable(f"{type(exc).__name__}: {exc}") from exc
