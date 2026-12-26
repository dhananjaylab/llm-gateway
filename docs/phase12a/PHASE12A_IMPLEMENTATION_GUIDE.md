# Phase 12a — Shadow mirror and paired comparison (implementation guide)

Decisions G1–G10 are in `PHASE12_KICKOFF_SCOPING.md`; the diagram is `PHASE12_ARCHITECTURE.png`.
12a measures a candidate model on a sample of real traffic **without any user ever seeing it**. It changes
no routing. Canary traffic split and auto-rollback are 12b; streaming scoring is 12c.

## What changed

| Area | File | Change |
|---|---|---|
| Rules | `app/routing/shadow_store.py` (new) | Redis hash `routing:shadow`: route → `{candidate, rate, enabled}`; request path is a dict lookup, every pod refreshes every `SHADOW_RULES_REFRESH_SECONDS` |
| Mirror | `app/routing/shadow.py` (new) | `ShadowMirror.observe()` (sync, never raises) → bounded queue → workers replay to the candidate **through this gateway** as `system-shadow`, score both arms, write metrics + one content-free record per pair to Redis stream `shadow:pairs` |
| Maths | `app/routing/compare.py` (new) | paired bad-rate difference + seeded bootstrap CI, exact McNemar, latency/cost ratios, `pairs_needed` |
| API | `app/api/admin_routing.py` (new) | team opt-in, rule CRUD, `GET .../report/{route}` (all audited) |
| Hook | `app/api/v1_chat.py` | 8 lines after `quality.observe` on the non-streaming success path |
| Config | `app/core/config.py`, `team_store.py` | `TeamConfig.shadow_enabled` (persisted, old teams read back `False`), 11 `SHADOW_*` settings |
| Wiring | `app/main.py` | judge now also created when only `SHADOW_ENABLED`; `shadow_rules` always present, `shadow` only when enabled **and** `SHADOW_API_KEY` set |
| Metrics | `app/observability/metrics.py` | `gen_ai_shadow_score`, `_pairs_total`, `_dropped_total`, `_queue_depth`, `_latency_seconds` |
| Alerts | `deploy/prometheus/quality.yml` | `ShadowDropRateHigh`, `ShadowCandidateFailing` (+ promtool cases; **CI is their first real run**) |
| Dashboard | `deploy/grafana/dashboards/quality.json` | 4 panels (ids 11–14) |
| Script | `scripts/provision_shadow_team.py` (new) | creates `system-shadow` |

Untouched, byte-identical to main: `app/resilience`, `app/ratelimit`, `app/providers`, `app/core/pricing.py`.

## Turning it on

1. Provision the team (key via env, budget required, one `--model` per approved candidate):
   `SHADOW_API_KEY=... python scripts/provision_shadow_team.py --budget-usd 50 --model <provider:model>`
   It has the semantic cache **off**, so a mirrored call can neither read nor write the shared cache.
2. Deploy with `SHADOW_ENABLED=true` and the same `SHADOW_API_KEY`.
3. Opt a team in: `PATCH /admin/routing/shadow/teams/{team}` `{"shadow_enabled": true}`.
4. Set a rule: `PUT /admin/routing/shadow/rules/{route}` `{"candidate": "provider:model", "rate": 0.05}`.
   Refused (422) unless the shadow team exists, has its cache off, and lists the candidate in `allowed_models`.
   `rate` is clamped to `SHADOW_MAX_RATE`. `route` is what clients request (a tier name or `provider:model`).
5. Read it: `GET /admin/routing/shadow/report/{route}?delta=0.05`.

Settings: `SHADOW_ENABLED` (false), `SHADOW_TEAM_ID` (system-shadow), `SHADOW_API_KEY`, `SHADOW_DEFAULT_RATE` 0.05,
`SHADOW_MAX_RATE` 0.25, `SHADOW_MAX_PER_MINUTE` 20, `SHADOW_QUEUE_MAX` 50, `SHADOW_WORKER_CONCURRENCY` 2,
`SHADOW_TIMEOUT_SECONDS` 30, `SHADOW_STREAM_MAXLEN` 5000, `SHADOW_RULES_REFRESH_SECONDS` 15.

## What is and is not mirrored

Mirrored: non-streaming, no tools, non-empty answer, opted-in team, a rule for the requested route, a candidate
different from the model that served, and the sampling draw + per-minute cap pass. Never mirrored: the
`system-shadow` and `system-eval` teams (loop guard), streaming, tool calls.
Failure never reaches the client: a full queue, a candidate error, an exhausted shadow budget and a judge failure are
all counted drops (`gen_ai_shadow_dropped_total{reason}`).

## Privacy

The replayed request and both answers exist only in the queue/worker, redacted and capped, and are discarded after
scoring (and on shutdown). The `shadow:pairs` record, metrics and logs hold ids, model names, scores, latencies and
costs — never text. **Mirroring sends production prompts to the candidate's provider.** Which providers may receive
them is your data-handling decision; the control is the shadow team's `allowed_models` allow-list.

## Reading the report

Per scorer: bad rates for both arms, the paired difference (candidate − primary, positive = candidate fails more),
a 95% bootstrap interval, discordant counts, exact McNemar p, and a verdict (`insufficient_data` below 30 pairs,
`candidate_worse`, `candidate_better`, `no_significant_difference`). **No significant difference is not
equivalence**: each scorer also gives `pairs_needed_for_delta`. The judge arm is included only when the judge was
calibrated (G10); otherwise the report says heuristics only. Heuristics catch format/truncation/JSON/refusal
failures, not wrong answers.

## Tests (+42, suite 910 → 952 passed / 37 skipped)

`test_shadow_compare.py` (10): known values, determinism, verdicts, no verdict on small n, table from the scoping doc.
`test_shadow_mirror.py` (30): rule store, every guard, caps, error mapping (402/429/500/timeout/connect/empty),
both-arm scoring and redaction, judge only when calibrated, no content in Redis, admin validation and audit,
end to end through the real app (incl. exhausted shadow budget).
`test_quality_rules.py` (+2 cases, alert set updated).
