"""
Prometheus metrics (TRD, "Export Prometheus metrics"; Document 05's
Prometheus metrics schema table -- the 9 metrics below, verbatim names
and labels).

Scoped to a per-app `CollectorRegistry`, never `prometheus_client`'s
process-global `REGISTRY`: every other piece of per-request state in this
codebase (RateLimiter, CircuitBreaker, BudgetEnforcer...) is already
instantiated fresh per FastAPI app instance and hung off `app.state`,
precisely so tests/unit/conftest.py's fresh-app-per-test fixture works. A
module-level `Counter`/`Histogram`/`Gauge` registered against the global
`REGISTRY` would raise "Duplicated timeseries in CollectorRegistry" the
moment a second test built a second app in the same process (each app
would try to register the same metric name again). `GatewayMetrics` is
that same per-app-state pattern applied to metrics; `build_metrics()` is
called once per app in app/main.py's lifespan.

HISTOGRAM NOTE (Phase 4 "search first" finding): Prometheus's own native
histograms have been server-side stable since v3.8, but `prometheus_client`'s
*authoring* side only recently grew narrow, OpenMetrics-2.0-content-
negotiation-only native-histogram exposition -- not the mature default
path the TRD assumed ("Prometheus 3.x's native histogram support is used
for the two latency histograms"). Both latency histograms below are
classic (pre-declared bucket boundaries) `Histogram`s instead, with
buckets hand-tuned for what this gateway actually measures (sub-10ms
gateway overhead up through a slow multi-second generation) rather than
prometheus_client's generic web-request defaults, which are too coarse
below 100ms -- exactly where this gateway's own P99 target lives.

CIRCUIT-STATE GAUGE NUMBERING -- READ BEFORE TOUCHING THIS FILE: Document
05 defines `gen_ai_circuit_breaker_state` as "0=Closed, 1=Half-Open,
2=Open". This is a DIFFERENT ordering from circuit_check.lua/
circuit_record.lua's own internal `state_code` (0=closed, 1=open,
2=half_open, per circuit_check.lua's own comment) -- the two numberings
swap 1 and 2. `circuit_state_to_gauge_value()` below is the ONE place
that conversion happens; every call site converts through the STATE
STRING ("closed"/"open"/"half_open") and this function, never through the
Lua layer's raw int, specifically so this swap can't silently invert in a
second call site.

PHASE 9B ADDITIONS -- `cache_requests_total`, `cache_similarity`,
`cache_entries`, `cache_savings_usd_total`. Flagged beyond Document 05's
original nine (same honesty convention `budget_utilization_ratio` already
established in Phase 4) -- see docs/PHASE9B_KICKOFF_SCOPING.md Sec 8.
`cache_similarity` is observed on every semantic-layer lookup ATTEMPT,
hit or not, deliberately: the whole point is having real-traffic data to
tune `CACHE_SIMILARITY_THRESHOLD` against later, which only works if
misses are in the histogram too, not just hits.
"""

from __future__ import annotations

from dataclasses import dataclass

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

# Seconds. Deliberately not prometheus_client's default web-latency
# buckets (which are too coarse below 100ms) -- spans the gateway's own
# <10ms overhead SLA up through a slow, multi-second non-streamed
# generation.
_REQUEST_DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30, 60)
# TTFT is streaming-only and sub-second-focused -- finer low-end
# resolution than the full-request histogram above.
_TTFT_BUCKETS = (0.05, 0.1, 0.25, 0.5, 0.75, 1, 1.5, 2, 3, 5, 10)
# Phase 9b: similarity scores live in [0, 1]; finer resolution clustered
# near the CACHE_SIMILARITY_THRESHOLD default (0.97) is what actually
# matters for tuning it later against real traffic
# (docs/PHASE9B_KICKOFF_SCOPING.md Sec 4.2), not an evenly-spread range.
_CACHE_SIMILARITY_BUCKETS = (0.5, 0.7, 0.8, 0.85, 0.9, 0.93, 0.95, 0.97, 0.98, 0.99, 0.995, 1.0)

# Phase 11b: scores are in [0, 1]; the judge emits quarters, heuristics 0/1.
_EVAL_SCORE_BUCKETS = (0.0, 0.25, 0.5, 0.75, 1.0)

# Document 05: "0=Closed, 1=Half-Open, 2=Open" -- see module docstring.
_CIRCUIT_GAUGE_VALUES = {"closed": 0, "half_open": 1, "open": 2}


def circuit_state_to_gauge_value(state: str) -> int:
    """`state` is the human string CircuitBreaker already uses
    ("closed"/"open"/"half_open"), never circuit_check.lua's raw
    state_code int -- see the module docstring's numbering warning."""
    return _CIRCUIT_GAUGE_VALUES.get(state, 0)


@dataclass
class GatewayMetrics:
    """One instance per app (`app.state.metrics`). Every metric is bound
    to `registry`, never prometheus_client's global `REGISTRY` -- see
    module docstring."""

    registry: CollectorRegistry
    requests_total: Counter
    token_usage_total: Counter
    cost_usd_total: Counter
    request_duration_seconds: Histogram
    # Phase 13a (see app/observability/attempts.py for what counts as an attempt).
    provider_attempts_total: Counter
    provider_attempt_duration_seconds: Histogram
    team_request_duration_seconds: Histogram
    time_to_first_token_seconds: Histogram
    fallback_events_total: Counter
    circuit_breaker_state: Gauge
    rate_limit_applied_total: Counter
    budget_applied_total: Counter
    # FLAGGED ADDITION, 10th metric beyond Document 05's literal table of
    # 9: none of those 9 make a PromQL "team approaching 80% of budget"
    # alert rule (the TRD's own Phase 4 build task: "team approaching
    # budget cap") actually expressible -- gen_ai_budget_applied_total
    # only increments on the *hard* 402 block, and gen_ai_cost_usd_total
    # has no per-team cap to divide against. This gauge is the minimal fix:
    # updated at the same point app/ratelimit/budget.py already computes
    # spend/cap for the X-Budget-Warning response header, so it's not new
    # bookkeeping, just also exporting a number that already existed.
    # See deploy/prometheus/alerts.yml's header for the resulting rule.
    budget_utilization_ratio: Gauge
    # -- Phase 9b: semantic response caching (flagged additions, same
    # honesty convention as budget_utilization_ratio above -- see module
    # docstring and docs/PHASE9B_KICKOFF_SCOPING.md Sec 8) ---------------
    cache_requests_total: Counter
    cache_similarity: Histogram
    cache_entries: Gauge
    cache_savings_usd_total: Counter
    # -- Phase 10a: process lifecycle (flagged additions; `gateway_` prefix,
    # not `gen_ai_`, because these describe the gateway process itself, not
    # an LLM interaction -- see docs/PHASE10_KICKOFF_SCOPING.md Sec 4) -----
    in_flight_requests: Gauge
    draining: Gauge
    config_listener_connected: Gauge
    config_listener_reconnects_total: Counter
    redis_ping_ok: Gauge
    redis_failovers_total: Counter
    config_stale_served_total: Counter
    # -- Phase 11b: online quality scoring (flagged additions; scores only,
    # never content -- docs/PHASE11_KICKOFF_SCOPING.md E6) ------------------
    eval_score: Histogram
    eval_scored_total: Counter
    eval_dropped_total: Counter
    eval_stream_skipped_total: Counter
    eval_queue_depth: Gauge
    eval_judge_calibrated: Gauge
    shadow_score: Histogram
    shadow_pairs_total: Counter
    shadow_dropped_total: Counter
    shadow_queue_depth: Gauge
    shadow_latency_seconds: Histogram
    canary_requests_total: Counter
    canary_latency_seconds: Histogram
    canary_scored_total: Counter
    canary_weight: Gauge
    canary_rolled_back: Gauge
    canary_rollbacks_total: Counter
    canary_degraded: Gauge
    canary_guard_errors_total: Counter


def build_metrics(registry: CollectorRegistry | None = None) -> GatewayMetrics:
    registry = registry if registry is not None else CollectorRegistry()
    return GatewayMetrics(
        registry=registry,
        requests_total=Counter(
            "gen_ai_requests_total",
            "Total volume of requests routed through the gateway.",
            ["team_id", "provider", "model", "status"],
            registry=registry,
        ),
        token_usage_total=Counter(
            "gen_ai_token_usage_total",
            "Accumulated input, output, and cached token throughput.",
            ["team_id", "provider", "model", "type"],
            registry=registry,
        ),
        cost_usd_total=Counter(
            "gen_ai_cost_usd_total",
            "Cumulative spending in USD per team and model.",
            ["team_id", "provider", "model"],
            registry=registry,
        ),
        request_duration_seconds=Histogram(
            "gen_ai_server_request_duration_seconds",
            "End-to-end request latency distribution.",
            ["provider", "model", "status"],
            buckets=_REQUEST_DURATION_BUCKETS,
            registry=registry,
        ),
        provider_attempts_total=Counter(
            "gen_ai_provider_attempts_total",
            "Chain links tried or skipped, one outcome per link per request; streams count when they end.",
            ["route", "provider", "model", "outcome"],
            registry=registry,
        ),
        provider_attempt_duration_seconds=Histogram(
            "gen_ai_provider_attempt_duration_seconds",
            "Time one link took. For streams this is the time to the first chunk.",
            ["provider", "model", "outcome", "mode"],
            buckets=_REQUEST_DURATION_BUCKETS,
            registry=registry,
        ),
        team_request_duration_seconds=Histogram(
            "gen_ai_team_request_duration_seconds",
            "End-to-end request latency per team.",
            ["team_id", "status"],
            buckets=_REQUEST_DURATION_BUCKETS,
            registry=registry,
        ),
        time_to_first_token_seconds=Histogram(
            "gen_ai_server_time_to_first_token_seconds",
            "TTFT latency distribution for streaming calls.",
            ["provider", "model"],
            buckets=_TTFT_BUCKETS,
            registry=registry,
        ),
        fallback_events_total=Counter(
            "gen_ai_fallback_events_total",
            "Total frequency of failover execution triggers.",
            ["primary_provider", "fallback_provider"],
            registry=registry,
        ),
        circuit_breaker_state=Gauge(
            "gen_ai_circuit_breaker_state",
            "Current circuit state (0=Closed, 1=Half-Open, 2=Open).",
            ["provider", "model"],
            registry=registry,
        ),
        rate_limit_applied_total=Counter(
            "gen_ai_rate_limit_applied_total",
            "429s issued, by RPM vs. TPM.",
            ["team_id", "limit_type"],
            registry=registry,
        ),
        budget_applied_total=Counter(
            "gen_ai_budget_applied_total",
            "402/403s issued for budget exhaustion.",
            ["team_id"],
            registry=registry,
        ),
        budget_utilization_ratio=Gauge(
            "gen_ai_budget_utilization_ratio",
            "Current spend / cap for a team's active budget period (not one of Document 05's "
            "original 9 -- added to make an 80%-of-budget alert rule expressible; see this "
            "module's docstring).",
            ["team_id"],
            registry=registry,
        ),
        cache_requests_total=Counter(
            "gen_ai_cache_requests_total",
            "Cache-layer outcome per request (Phase 9b): exact_hit, semantic_hit, miss, or "
            "ineligible. See docs/PHASE9B_KICKOFF_SCOPING.md Sec 8.",
            ["team_id", "layer"],
            registry=registry,
        ),
        cache_similarity=Histogram(
            "gen_ai_cache_similarity",
            "Similarity score observed on every semantic cache lookup attempt, hit or not -- "
            "recorded regardless of outcome so CACHE_SIMILARITY_THRESHOLD can be tuned against "
            "real traffic (Phase 9b).",
            ["team_id"],
            buckets=_CACHE_SIMILARITY_BUCKETS,
            registry=registry,
        ),
        cache_entries=Gauge(
            "gen_ai_cache_entries",
            "Current entry count per team and cache layer (Phase 9b).",
            ["team_id", "layer"],
            registry=registry,
        ),
        cache_savings_usd_total=Counter(
            "gen_ai_cache_savings_usd_total",
            "USD the cached entry originally cost, credited on every cache hit -- the direct "
            "number for the Business dashboard's savings-from-caching panel (Phase 9b).",
            ["team_id"],
            registry=registry,
        ),
        in_flight_requests=Gauge(
            "gateway_in_flight_requests",
            "HTTP requests currently being handled by this instance, open SSE streams included; "
            "health/metrics probes are excluded (Phase 10a).",
            registry=registry,
        ),
        draining=Gauge(
            "gateway_draining",
            "1 while this instance is draining for shutdown, else 0 (Phase 10a).",
            registry=registry,
        ),
        config_listener_connected=Gauge(
            "gateway_config_listener_connected",
            "1 while the pub/sub config-reload listener for a channel is subscribed, 0 while it is "
            "down or reconnecting. A listener stuck at 0 means that instance may serve stale config "
            "(Phase 10a).",
            ["channel"],
            registry=registry,
        ),
        config_listener_reconnects_total=Counter(
            "gateway_config_listener_reconnects_total",
            "Times a config-reload listener lost its subscription and had to reconnect (Phase 10a).",
            ["channel"],
            registry=registry,
        ),
        redis_ping_ok=Gauge(
            "gateway_redis_ping_ok",
            "1 if the last /readyz Redis ping succeeded, 0 if it failed. Updated by readiness "
            "probes, so it only moves while something is probing (Phase 10a).",
            registry=registry,
        ),
        redis_failovers_total=Counter(
            "gen_ai_redis_failovers_total",
            "Redis master changes observed via Sentinel (a failover or manual switchover). "
            "Only moves in REDIS_MODE=sentinel (Phase 10b).",
            registry=registry,
        ),
        config_stale_served_total=Counter(
            "gen_ai_config_stale_served_total",
            "Reads served from a store's stale-if-error copy because Redis was unreachable "
            "(Phase 10b). store=auth: an API key's team; store=org: an org's config. "
            "Non-zero means a Redis outage is in progress.",
            ["store"],
            registry=registry,
        ),
        eval_score=Histogram(
            "gen_ai_eval_score",
            "Online quality score in [0, 1] (1 = good) for a sampled response, per scorer "
            "(Phase 11b). Observed only for teams that opted in; carries no content. "
            "`sampled_for` (Phase 11c) is why the sample was taken -- base, fallback or "
            "semantic_cache_hit -- so the boosted populations can be compared with `base` "
            "instead of being mixed into it.",
            ["route", "model", "provider", "scorer", "sampled_for"],
            buckets=_EVAL_SCORE_BUCKETS,
            registry=registry,
        ),
        eval_scored_total=Counter(
            "gen_ai_eval_scored_total",
            "Samples that received at least one score (Phase 11c). Per team so a team whose scoring "
            "silently stopped is detectable; the score histogram deliberately has no team label.",
            ["team_id"],
            registry=registry,
        ),
        eval_dropped_total=Counter(
            "gen_ai_eval_dropped_total",
            "Samples or scores dropped before reaching a sink (Phase 11b). reason: queue_full, "
            "rate_cap, judge_budget, judge_rate_limited, judge_unavailable, judge_bad_output, "
            "scorer_error, sink_error, observe_error, worker_error.",
            ["reason"],
            registry=registry,
        ),
        eval_queue_depth=Gauge(
            "gen_ai_eval_queue_depth",
            "Samples waiting for a scorer on this pod (Phase 11b); bounded by EVAL_QUEUE_MAX.",
            registry=registry,
        ),
        shadow_score=Histogram(
            "gen_ai_shadow_score",
            "Score (0..1) of one arm of a shadow pair (Phase 12a). arm=primary is what the client got, "
            "arm=candidate is the mirrored replay; both are scored with the same scorers. Bounded labels: "
            "route is a tier or model id from a shadow rule, model is that rule's candidate or the "
            "primary's served model, scorer is a fixed set.",
            ["route", "arm", "model", "scorer"],
            buckets=(0.0, 0.25, 0.5, 0.75, 1.0),
            registry=registry,
        ),
        shadow_pairs_total=Counter(
            "gen_ai_shadow_pairs_total",
            "Shadow pairs fully scored (both arms), by route (Phase 12a).",
            ["route"],
            registry=registry,
        ),
        shadow_dropped_total=Counter(
            "gen_ai_shadow_dropped_total",
            "Shadow samples dropped before a pair was produced, by reason: rate_cap, queue_full, "
            "observe_error, worker_error, candidate_budget, candidate_rate_limited, candidate_timeout, "
            "candidate_error, candidate_empty, scorer_error, sink_error, judge_* (Phase 12a).",
            ["reason"],
            registry=registry,
        ),
        shadow_queue_depth=Gauge(
            "gen_ai_shadow_queue_depth",
            "Mirrored requests waiting for a worker on this pod; bounded by SHADOW_QUEUE_MAX (Phase 12a).",
            registry=registry,
        ),
        shadow_latency_seconds=Histogram(
            "gen_ai_shadow_latency_seconds",
            "Wall-clock latency of each arm of a shadow pair (Phase 12a).",
            ["route", "arm"],
            buckets=(0.25, 0.5, 1, 2, 4, 8, 16, 32),
            registry=registry,
        ),
        canary_requests_total=Counter(
            "gen_ai_canary_requests_total",
            "Requests that took part in a canary, by route, variant (baseline|candidate) and outcome: "
            "ok, error (request failed), fallback (candidate arm only: the candidate did not serve it) "
            "(Phase 12b). Cache hits and streaming requests are not counted.",
            ["tier", "variant", "outcome"],
            registry=registry,
        ),
        canary_latency_seconds=Histogram(
            "gen_ai_canary_latency_seconds",
            "Gateway latency of requests SERVED by each canary arm (Phase 12b).",
            ["tier", "variant"],
            buckets=(0.25, 0.5, 1, 2, 4, 8, 16, 32),
            registry=registry,
        ),
        canary_scored_total=Counter(
            "gen_ai_canary_scored_total",
            "Online-eval samples attributed to a canary arm, by whether a heuristic scorer flagged them "
            "(result=bad|ok) (Phase 12b).",
            ["tier", "variant", "result"],
            registry=registry,
        ),
        canary_weight=Gauge(
            "gen_ai_canary_weight",
            "Share of a route's traffic currently sent to the canary candidate (0 once rolled back or "
            "stopped).",
            ["tier"],
            registry=registry,
        ),
        canary_rolled_back=Gauge(
            "gen_ai_canary_rolled_back",
            "1 for 24 hours after the guard rolled a canary back; cleared by DELETE "
            "/admin/routing/canaries/{route}.",
            ["tier"],
            registry=registry,
        ),
        canary_rollbacks_total=Counter(
            "gen_ai_canary_rollbacks_total",
            "Rollbacks performed by the guard on this pod, by trigger.",
            ["tier", "trigger"],
            registry=registry,
        ),
        canary_degraded=Gauge(
            "gen_ai_canary_degraded",
            "1 while canary traffic is pinned to 0% because canary state or window counters cannot be read.",
            registry=registry,
        ),
        canary_guard_errors_total=Counter(
            "gen_ai_canary_guard_errors_total",
            "Guard passes that could not read window counters or state (Phase 12b).",
            registry=registry,
        ),
        eval_stream_skipped_total=Counter(
            "gen_ai_eval_stream_skipped_total",
            "Sampled streams that were not scored, by reason: over_cap (answer longer than "
            "EVAL_STREAM_CAPTURE_CHARS), incomplete (client disconnect, upstream error, no finish), tools "
            "(tool-call fragments). Expected skips, not pipeline failures: they are kept out of "
            "gen_ai_eval_dropped_total so EvalDropRateHigh keeps its meaning (Phase 12c).",
            ["reason"],
            registry=registry,
        ),
        eval_judge_calibrated=Gauge(
            "gen_ai_eval_judge_calibrated",
            "1 when a calibration with verdict 'usable' is recorded for the DEPLOYED judge model and "
            "rubric, else 0 (none recorded, trend_only / not_usable, or stale after a model or rubric "
            "change). Phase 11c-2; judge alerts are drift signals while this is 0.",
            registry=registry,
        ),
    )


def record_token_usage_and_cost(
    metrics: GatewayMetrics | None,
    *,
    team_id: str,
    provider: str,
    model: str,
    usage,
    cost_usd: float,
) -> None:
    """Shared by the non-streaming and streaming response paths in
    app/api/v1_chat.py -- both know `usage`/`cost_usd` at the same
    logical point (right after budget's `record_spend`), so this avoids
    two independently-drifting call sites."""
    if metrics is None:
        return
    for token_type, count in (
        ("input", usage.input_tokens),
        ("output", usage.output_tokens),
        ("cache_read", usage.cache_read_input_tokens),
        ("cache_creation", usage.cache_creation_input_tokens),
    ):
        if count:
            metrics.token_usage_total.labels(
                team_id=team_id, provider=provider, model=model, type=token_type
            ).inc(count)
    if cost_usd:
        metrics.cost_usd_total.labels(team_id=team_id, provider=provider, model=model).inc(cost_usd)


def observe_request_duration(
    metrics: GatewayMetrics, *, team_id: str, provider: str, model: str, status: str, seconds: float
) -> None:
    """One call per finished request: feeds the existing per-model histogram and the per-team one, so
    the two cannot drift apart. Team and model are separate histograms to keep the series count down."""
    metrics.request_duration_seconds.labels(provider=provider, model=model, status=status).observe(seconds)
    metrics.team_request_duration_seconds.labels(team_id=team_id, status=status).observe(seconds)
