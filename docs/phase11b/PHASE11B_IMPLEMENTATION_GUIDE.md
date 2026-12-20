# Phase 11b — Online sampled quality scoring (implementation guide)

Diagram: `docs/phase11b/PHASE11B_ARCHITECTURE.png`. Decisions E2–E6, E8 from `docs/phase11a/PHASE11_KICKOFF_SCOPING.md`.

## What it does
For teams that opt in, a sample of live **non-streaming** responses is scored by cheap heuristics (format, truncation, JSON validity, refusal) and optionally an LLM judge. Only scores and ids are stored. It observes; it never delays, alters or rejects a request.

## Privacy model (the part to review)
- Two switches, both default off: `EVAL_ONLINE_ENABLED` (gateway) and `eval_enabled` (per team).
- Sampled prompt/response are passed through `redact_pii()` **always**, even if the team's own `pii_redaction` is off (deviation from E2's wording: stricter), then length-capped.
- Content exists only in a bounded in-memory queue and the worker. It is never logged, never a span attribute or metric label, never written to Redis. Queued samples are discarded on shutdown.
- Known limit: `redact_pii` covers email, SSN and a US-style phone pattern only; names, addresses and other formats pass through to the judge model (which is a provider you already send traffic to).

## Files
| Path | Change |
|---|---|
| `app/quality/scorers.py`, `judge.py`, `service.py` | new: scorers, judge, sampler + queue + workers + sinks |
| `app/api/admin_quality.py` | new: `GET/PATCH /admin/evals/config/{team}`, `GET /admin/evals` |
| `app/api/v1_chat.py` | two `observe()` calls (semantic hit; non-streaming success) |
| `app/main.py` | builds/starts/stops the service (only when enabled) |
| `app/core/config.py`, `team_store.py` | `eval_*` settings; `eval_enabled`, `eval_sample_rate` on teams |
| `app/observability/metrics.py` | `gen_ai_eval_score`, `gen_ai_eval_dropped_total`, `gen_ai_eval_queue_depth` |
| `scripts/provision_eval_judge_team.py` | creates the `system-eval` team (budget required, key from env) |
| `.env.example`, tests | env docs; `test_quality_scoring.py` (71), `test_eval_judge_provisioning.py` (4) |

Protected surfaces (`app/resilience`, `app/ratelimit`, `app/providers`, `app/core/pricing.py`) are byte-identical to main.

## Turn it on
1. Create the judge team (budget is the cost ceiling; no default):
   `EVAL_JUDGE_API_KEY=... python scripts/provision_eval_judge_team.py --budget-usd 25 --model <judge>`
2. Env (Helm: `config:` for the plain ones, the Secret for the key): `EVAL_ONLINE_ENABLED=true`, `EVAL_JUDGE_ENABLED=true`, `EVAL_JUDGE_API_KEY`, `EVAL_JUDGE_MODEL`. Heuristics-only works without steps 1 and the judge vars.
3. Opt a team in: `PATCH /admin/evals/config/{team}` `{"eval_enabled": true, "eval_sample_rate": 0.02}` (omit the rate to use `EVAL_BASE_SAMPLE_RATE`; `clear_sample_rate: true` reverts).
4. Read: `GET /admin/evals?team_id=...` (newest first; `mean_scores_reliable` is false under 20 samples). Prometheus: `gen_ai_eval_score`.

## Behaviour to know
- Sampling: team rate (default 2%), raised to 25% for fallback-served and semantic-cache-hit responses; exact cache hits are skipped. Per-pod cap `EVAL_MAX_PER_MINUTE` bounds judge spend. Full queue drops and counts.
- Loop guard: requests from `EVAL_JUDGE_TEAM_ID` are never sampled.
- Judge failures (budget 402, 429, 5xx, unparsable reply) are counted as `gen_ai_eval_dropped_total{reason="judge_*"}`; heuristic scores still land.
- Streaming responses are **not** scored in 11b.
- The stream entry records `judge_same_provider`; choose a judge from a different family than the traffic.

## Deviations from the scoping doc
Always-redact (above); streaming deferred; judge default model is a tier name (`tier-2-fast`), set it explicitly.

## Not covered
Judge accuracy (needs ~50 human labels: 11c); alert rules (11c); OTel event name is Development-status and may be renamed; multi-pod aggregation is via Prometheus/stream, caps are per pod.
