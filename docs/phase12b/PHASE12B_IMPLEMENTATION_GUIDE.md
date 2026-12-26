# Phase 12b — Canary split and automatic rollback (implementation guide)

Decisions G2, G3, G6, G7, G8, G10 in `PHASE12_KICKOFF_SCOPING.md`; diagram `PHASE12_ARCHITECTURE.png`.
A canary sends a small, fixed share of one route's traffic to a candidate model and **pulls it back by itself if it
is measurably worse**. It can never promote itself: raising a weight or changing a tier is always a person.

## What changed

| Area | File | Change |
|---|---|---|
| State | `app/routing/canary_store.py` (new) | Redis hash `routing:canary` (route → run record); audited writes; atomic rollback (WATCH/MULTI) so exactly one pod performs and reports it; `degraded` pins traffic to 0% when state is unreadable |
| Selector | `app/routing/selector.py` (new) | between `resolve_chain` and `execute_non_streaming`: deterministic hash(run, sticky key or random id) < weight → chain = `[candidate] + the tier's own chain` |
| Counters | `app/routing/window.py` (new) | per-minute Redis counters per arm (requests, errors, latency histogram, scored/bad, judge scored/bad); written in batches, never per request |
| Guard | `app/routing/guard.py` (new) | pure `evaluate()` + `CanaryGuard` loop; breach → weight 0, state `rolled_back`, audit row, metric |
| API | `app/api/admin_canary.py` (new) | list/get/PUT/stop/DELETE; no promote endpoint |
| Hook | `app/api/v1_chat.py` | selection after `resolve_chain`; outcome counted around `execute_non_streaming`; `X-Gateway-Variant`; candidate answers not cache-written, not shadow-mirrored |
| Eval | `app/quality/service.py` | optional `canary=(tier, run_id, variant)` on `observe`; scored samples are counted per arm |
| CLI | `evals/canary_plan.py` (new) | how long a canary must run, from your numbers |
| Config | `app/core/config.py` | `ROUTING_CANARY_ENABLED` (false), `_MAX_WEIGHT` 0.10, `_START_WEIGHT` 0.01, `ROUTING_REFRESH_SECONDS` 10, `_STALE_AFTER_SECONDS` 60, `_FLUSH_SECONDS` 5, `_GUARD_INTERVAL_SECONDS` 30 |
| Metrics | `app/observability/metrics.py` | `gen_ai_canary_{requests_total,latency_seconds,scored_total,weight,rolled_back,rollbacks_total,degraded,guard_errors_total}` |
| Alerts/dash | `deploy/prometheus/quality.yml`, `deploy/grafana/dashboards/quality.json` | `CanaryRolledBack`, `CanaryGuardBlind` (+ promtool cases); 4 panels |

Untouched, byte-identical to main: `app/resilience`, `app/ratelimit`, `app/providers`, `app/core/pricing.py`.
**Deviation from the scoping doc:** canaries have their own `gen_ai_canary_*` metrics instead of a `variant` label on the
existing request/eval metrics, so no current dashboard, SLO rule or alert can change meaning. State is one hash
(`routing:canary`) rather than a key per route.

## Running one

1. Deploy with `ROUTING_CANARY_ENABLED=true` (nothing routes differently until a canary exists).
2. Size it first: `python -m evals.canary_plan --baseline-bad-rate 0.05 --min-regression 0.05 --requests-per-day N`.
   A quiet route cannot reach a quality verdict in reasonable time; the plan says so rather than letting silence read as safe.
3. Start: `PUT /admin/routing/canaries/{route}` `{"candidate":"provider:model","weight":0.01}`. Refused (422) if the
   weight exceeds the cap, the route is unknown, the candidate is the route's first link, cannot be resolved here, or
   has no pricing entry (its spend would be unmetered). Optional `triggers` are **locked for the life of the run**.
4. Watch: `GET /admin/routing/canaries/{route}` — both arms' window, every trigger with `evaluated`/`breached`, duration.
5. Ramp by PUT-ing a higher weight (audited). **Promote** by editing the tier yourself, then DELETE the record.
6. After a rollback: read the trigger and window, then start a new run with `"acknowledge_rollback": true` or DELETE.

## How the guard decides (defaults; fixed per run)

Window 30 min, from Redis counters (never Prometheus). A trigger can fire only when **both** arms have the minimum samples.
- **Error rate**: candidate rate ≥ 1.5× max(baseline, 1%) **and** the candidate's Wilson lower bound exceeds the baseline rate (min 50 requests/arm).
- **p95 latency**: served-request p95 ratio ≥ 1.3 (min 50 served/arm). p95 is read from a ×1.12 geometric histogram, so it can over-read by ≤12%.
- **Heuristic bad rate**: Newcombe lower bound of (candidate − baseline) ≥ 5 points (min 100 scored/arm).
- **Judge bad rate**: same, only while `gen_ai_eval_judge_calibrated` is 1 (G10); otherwise reported as "not calibrated".
The candidate arm counts a request as **failed** when the candidate did not serve it (error, circuit open, or the
normal chain answered instead) — the client still gets an answer from the normal chain.

## Fail-safe behaviour

- State unreadable for `ROUTING_STALE_AFTER_SECONDS`, or the guard cannot read its counters → every canary pinned to
  0% (`gen_ai_canary_degraded`, alert `CanaryGuardBlind`); recovers by itself on the next good read.
- A flush that fails keeps its counts for the next attempt; recording never raises or blocks.
- Several pods deciding at once: one transaction wins, only the winner audits and counts the rollback.

## Scope limits (say these out loud)

- **Non-streaming only.** A stream has no guard visibility until 12c, so streaming requests never join a canary.
- Cache hits are not attributed to an arm; candidate answers are never written to the shared cache (baseline-arm answers are).
- `system-*` teams never join a canary. A candidate-arm answer is not shadow-mirrored.
- The candidate is reached through the tier's chain, so it is **not** checked against each team's `allowed_models`
  (same trust model as any model in a tier chain). Choose candidates accordingly.
- The online eval samples at the team's normal rate on both arms; only opted-in teams contribute quality counts.

## Tests (+47 → 999 passed / 37 skipped)

`test_canary_core.py` (31): trigger maths incl. noise cases, store, concurrent rollback, fail-safe pins, counters across
pods, guard, selector. `test_canary_api.py` (10): validation, lifecycle, end to end through the real app (split, sticky,
failing candidate never fails the client, guard rollback returns traffic to baseline, cache isolation, no boosted
sampling). `test_canary_plan.py` (6). `test_quality_rules.py` alert set updated.
