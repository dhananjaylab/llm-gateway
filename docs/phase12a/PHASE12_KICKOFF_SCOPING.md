# Phase 12 — Eval-driven routing: kickoff scoping

Base: main 444aa06 (Phase 11c-2 merged; 910 passed / 37 skipped, CI green except SonarCloud).
Status: **design only, awaiting sign-off.** "continue" = accept G1–G10 as written. Diagram: `PHASE12_ARCHITECTURE.png`.

## 1. What this phase is for

Phase 11 can now *measure* quality per route, model and provider. Phase 12 uses that measurement to make
model and provider changes **safely**: try a candidate on real traffic without risk (shadow), expose it to a
small live slice (canary), and pull it back automatically if it is worse. It does **not** let the judge steer
production traffic on its own (G2).

## 2. Constraints from the code as it stands

- `FallbackRouter.resolve_chain` / `execute_*` (`app/resilience/fallback.py`) are protected surfaces. Phase 12
  must not edit them. The seam is the `chain` list that `v1_chat.py` already hands to `execute_*`: a new
  transformer sits between the two calls and returns a different list. If a canary link is promoted to the head,
  the existing fallback behaviour (circuit breaker, retry, failover to the next link) applies to it unchanged, so a
  failing candidate falls back to the baseline automatically.
- Tier chains come from `TiersConfigStore` (Phase 9a, hot-reloaded). Canary state is separate (Redis), so a canary
  never edits `tiers.yaml` and rollback never needs a deploy.
- Phase 11b scoring is non-streaming only, opt-in per team, content in memory only, loop-guarded for the judge team.
- Phase 11c-2 calibration status decides whether the judge's numbers may gate anything.

## 3. Decisions for sign-off

| # | Decision | Recommendation | Why |
|---|---|---|---|
| G1 | Split | **12a** shadow mirror + paired comparison; **12b** canary split + auto-rollback + `evals.canary_plan`; **12c** streaming scoring + advisory quality ranking report | Each is independently useful and testable; shadow is zero user risk, so it ships first |
| G2 | Automation boundary | Automation may only **roll back** (weight to 0). Promotion, and any reordering of production chains, stays human | A judge-driven reorder is a feedback loop (Goodhart), and the judge is uncalibrated until you record a calibration |
| G3 | Seam | New `app/routing/` package: `RouteVariantSelector` transforms the chain in `v1_chat.py`. `app/resilience`, `ratelimit`, `providers`, `core/pricing.py` stay byte-identical | Keeps the protected-surface guarantee we have kept since Phase 8 |
| G4 | Shadow mechanism | Sampled, **non-streaming**, fired after the primary response is built, via the gateway in-process as team `system-shadow` (same pattern as the judge): own budget and rate limit, cache read and write **bypassed**, response discarded and held in memory only until scored. Loop guard: shadow and judge teams are never mirrored or sampled | Reuses auth, budget, metrics and tracing; a shadow can never touch a client or the shared cache |
| G5 | Pairing and scoring | Pair primary and shadow by `response_id`; score **both with the same rubric** (heuristics always, judge only when calibrated); report the paired difference, not two separate means. No pairwise "which is better" judge prompt | Same-rubric scoring is the documented practice for shadow comparisons; pairwise judges add position bias we would have to calibrate separately |
| G6 | Statistics and sample size | Reuse the 11c Wilson / two-proportion lower bound. `evals.canary_plan` prints required pairs for your baseline bad-rate and the smallest regression you care about, using n ≈ 1.5 × 16·p(1−p)/δ² per arm (80% power, 5% significance, 1.5× buffer for real-traffic variance); minimum canary duration 24 h | See the table in §5: detecting a 5-point shift at a 5% baseline needs about 456 scored samples per arm |
| G7 | Canary split | Per-request deterministic hash of (tier, request id) against `weight`; optional sticky key header. State in Redis (`routing:canary:{tier}`: candidate, weight, caps, state), hot-reloaded like 9a, changed only through an audited `PUT /admin/routing/canaries/{tier}`. Hard cap `ROUTING_CANARY_MAX_WEIGHT` (default 10%). Exact/semantic cache **hits are not attributed to a variant**, and canary responses are **not written to the cache** | Without this, baseline answers served from cache would contaminate the canary comparison, and candidate answers would leak into baseline traffic |
| G8 | Auto-rollback triggers (pre-registered at canary creation) | Candidate vs baseline over a rolling window, each needing a minimum sample: provider error rate ratio, p95 latency ratio, heuristic bad-rate gap lower bound above its threshold, judge gap only if calibrated. Any breach sets weight 0, state `rolled_back`, raises `CanaryRolledBack` (warning), and writes an audit row. Decisions read Redis window counters, not Prometheus, so the gateway never depends on its own monitoring | Triggers fixed before traffic flips so nobody tunes them after seeing results |
| G9 | Streaming scoring (12c) | Buffer streamed text up to a byte cap, score after the stream completes, drop (counted) if over the cap; the client stream is never delayed | Closes the biggest blind spot from 11b; kept last because it touches the streaming path |
| G10 | Judge gate | Canary and shadow quality gates use the judge **only when** `gen_ai_eval_judge_calibrated` is 1. Otherwise they use heuristics only and say so in the report | Ties Phase 12 to the 11c-2 calibration; no gating on an unmeasured judge |

## 4. Defaults I will use if you don't supply inputs

- Shadow: opt-in per tier, 5% mirror rate, shadow team budget required at provisioning (like `system-eval`), 30 s timeout.
- Canary: max weight 10%, starting weight 1%, minimum 24 h, rollback window 30 min, minimum 100 candidate samples before a quality trigger can fire (error and latency triggers need 50).
- Rollback thresholds: error-rate ratio 1.5x, p95 latency ratio 1.3x, heuristic bad-rate gap lower bound 5 points.
- Teams excluded from canary: none by default; `system-*` teams always excluded.

## 5. Sample size reality (computed, formula above)

Samples **per arm** to detect a regression of δ with 80% power:

| baseline bad-rate | δ = 2 pts | δ = 5 pts | δ = 10 pts |
|---|---|---|---|
| 2% | 1,176 | 189 | 48 |
| 5% | 2,850 | 456 | 114 |
| 10% | 5,401 | 865 | 217 |

At a 5% canary weight and the default 2% eval sampling, 456 candidate samples would take about 456,000 requests;
at 25% sampling about 36,000. So a canary on a low-traffic route will not reach a quality verdict in a sensible time,
and the plan tool says so up front. In that case shadow (which scores a fixed sample of everything) is the better
instrument, and the canary guards error rate and latency only.

## 6. What it will look like when built

12a: `app/routing/shadow.py`, `ShadowMirror` hook in `v1_chat.py`, `system-shadow` provisioning script, metrics
`gen_ai_shadow_score{route,candidate,scorer}`, `gen_ai_shadow_dropped_total{reason}`, paired-difference endpoint
`GET /admin/routing/shadow/{tier}`, alerts (shadow stalled, shadow budget), dashboard panels.
12b: `app/routing/{selector,canary_store,guard}.py`, admin routes, `X-Gateway-Variant` response header, `variant`
label on eval and request metrics, `evals.canary_plan`, `CanaryRolledBack` alert, promtool tests.
12c: streaming buffer scoring, `evals.route_report` (advisory quality / cost / latency ranking per tier, read-only).

Tests: selector determinism and weight accuracy over many ids, cap enforcement, cache bypass, loop guards,
protected-surface diff, rollback trigger unit tests with fake counters, a live run against the mock providers
(canary on a degraded mock candidate must roll back), mutation checks on every trigger.

## 7. Risks and what I cannot verify here

- Canary and shadow double or add spend on a route; the budgets and caps are the guard, and the shadow cost is
  billed at normal provider rates.
- Multi-pod counters: window counters live in Redis, so pods agree; a Redis outage freezes rollback decisions and
  pins the **last known weight**. I propose pinning to 0 on a Redis error instead (fail safe). Flag if you disagree.
- Real candidate quality, real traffic volumes and real judge behaviour are not testable in my sandbox; the live
  test uses mock providers. The first meaningful check is your own staging traffic.
- SonarCloud is red on main (Security/Reliability C on new code); I cannot see which findings. It will not get
  better if Phase 12 adds more code on top, so I suggest you paste the findings before 12b.

## 8. Inputs I would like from you (none block 12a)

1. First candidate model pair to trial, and the tier it replaces.
2. Shadow budget for `system-shadow`, and whether production teams' prompts may be mirrored to a different provider
   than they were routed to (a data-handling question that is yours to answer, not mine).
3. Who should receive `CanaryRolledBack` (default: the existing warning channel).

## Sources

- [LLM eval shadow traffic and canary (Future AGI)](https://futureagi.com/blog/llm-eval-shadow-traffic-canary-2026/): sample-size rule of thumb, 24–72 h holds, pre-registered rollback triggers, shadow cost. The page does not cover judge bias or calibration; the judge-gating rule (G10) is mine.
- [Canary deployment for AI models (MLflow)](https://mlflow.org/articles/what-is-canary-deployment-ai/), [Online LLM evaluation at the gateway (TrueFoundry)](https://www.truefoundry.com/fr/blog/online-llm-evaluation-gateway): consulted from search results only, not read in full.
