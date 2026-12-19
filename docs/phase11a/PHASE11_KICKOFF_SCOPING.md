# Phase 11 — Evals: kickoff scoping

Status: design only. No code until you sign off. "continue" = accept recommendations E1–E8 as written.

## What problem this solves

The gateway measures cost, latency, errors, fallbacks and cache hits. It cannot say whether the answers are good, whether a fallback provider answers as well as the primary, or whether the semantic cache returns wrong answers. Phase 11 adds that, without putting anything on the request path and without storing prompt content.

## Grounded in the current repo (main 5286e2a)

- The gateway is content-blind by design: prompt/completion capture is opt-in (`otel_capture_message_content`, `tracing.py`), a test (`test_no_prompt_leakage.py`) enforces it, and teams can set `pii_redaction`. Online evals must not break this.
- `gen_ai_*` metrics, fallback events, cache similarity and the `audit:admin_actions` capped Redis stream already exist; scores should reuse these patterns.
- Post-response work already has a safe home: `drain_state.spawn_background(...)` in `v1_chat.py`, which shutdown waits for.
- Nothing in `app/` mentions evaluation today.

## Research notes

- OpenTelemetry defines a `gen_ai.evaluation.result` event ([spec](https://raw.githubusercontent.com/open-telemetry/semantic-conventions-genai/main/docs/gen-ai/gen-ai-events.md)): required `gen_ai.evaluation.name`; score value and label conditionally required; `gen_ai.response.id` for correlation when the span is not available. Its status is **Development**, so the attribute names may change; isolate it behind one function.
- The common production pattern ([TrueFoundry](https://www.truefoundry.com/blog/online-llm-evaluation-gateway), [MLflow](https://mlflow.org/articles/continuous-llm-evaluation/)): a small random baseline (e.g. 2%) plus a higher rate on risky or recently changed routes, scored asynchronously, joined back by request id, alerting only when a drop exceeds sampling noise. Judges favour longer answers and their own model family and are inconsistent across runs, so calibrate against human labels and treat scores as trends.

## Proposed split

| Sub-phase | Delivers | Needs production content? |
| --- | --- | --- |
| 11a | Offline harness: datasets, runner, baseline comparison, CI gate | No |
| 11b | Online sampled scoring, score sinks, admin read API | Yes, opt-in per team |
| 11c | Quality alert rules, cache false-positive audit, judge calibration tooling | Scores only |

Order 11a, 11b, 11c. 11a carries no privacy decision and gives 11b its scorers and test fixtures.

## Decisions (recommended option first)

| # | Decision | Recommendation | Alternative and trade-off |
| --- | --- | --- | --- |
| E1 | Split and order | 11a offline, 11b online, 11c alerts and calibration | One phase: larger review surface, and online scoring would land before the harness that tests it |
| E2 | Content policy | Per-team `eval.enabled` (default off) and `sample_rate`. The sampled pair passes through that team's PII redaction, lives only in a bounded in-memory queue, and is never persisted; only scores and ids are stored | Persist samples in an encrypted store: enables human review and re-scoring, but adds a retention and compliance surface this gateway deliberately avoids |
| E3 | Scorers | Pluggable interface. Heuristic scorers (format, JSON validity, refusal detection, length) plus an LLM judge | Judge only: simpler, but the costliest scorer then runs on every sample |
| E4 | Judge execution | The judge calls go through the gateway itself as a dedicated `system-eval` team with its own budget and rate limits, and eval traffic is never itself scored (loop guard). Prefer a judge from a different model family than the response being scored | A direct provider client: bypasses budgets and observability, which is the point of this project |
| E5 | Sampling | Base rate 2% for enabled teams, boosted rates for fallback-served responses and semantic-cache hits, per-pod per-minute cap. A full queue drops the sample and increments `gen_ai_eval_dropped_total` | Fixed rate only: cheap, but under-samples exactly the responses most likely to be degraded |
| E6 | Score storage | Prometheus histogram `gen_ai_eval_score{route,model,provider,scorer}`, an OTel `gen_ai.evaluation.result` event keyed by `gen_ai.response.id`, and a capped Redis stream `eval:results` (ids and scores, no content) behind `GET /admin/evals` | Only an external tool (Langfuse, Phoenix): richer UI, but a new dependency and it would need content |
| E7 | Offline harness | `evals/` directory: JSONL cases with expectations (must-contain, regex, JSON schema, forbidden text, max latency), a runner against the gateway, a committed baseline, a CI gate with a noise tolerance. Gateway behaviours only: tier routing, fallback chain order, cache must-hit and must-NOT-hit pairs, policy prefix applied, PII redaction. Mock providers in CI | Provider-quality benchmarks in CI: flaky and costly; belongs in a manual or scheduled workflow with real keys |
| E8 | Boundaries | Evals observe and never block or alter a request. Out of scope: guardrail enforcement, human annotation UI (fits the Admin UI track), fine-tuning, application-level task success | Inline scoring that can reject a response: adds latency and a new failure mode on the hot path |

## What 11a would deliver on sign-off

`evals/` (schema, sample datasets, runner, baseline), `.github/workflows/evals.yml`, unit tests for the runner and expectations, an implementation guide. No change to `app/`.

## Risks and what I cannot verify

- LLM-judge quality cannot be proven here: tests use a deterministic fake judge. Real calibration needs your provider keys and about 50 human-labelled examples from you.
- Cost control rests on sampling rates and the `system-eval` budget; the right numbers depend on your traffic, so they ship as conservative defaults.
- The OTel evaluation event is Development status and may be renamed.
- Eval scores on a sample are noisy; alerts must carry a minimum sample size, or they will page on noise.

## Inputs I need from you (before 11b, not 11a)

1. Which teams opt in first.
2. Judge provider and model, and a monthly budget for `system-eval`.
3. Confirmation that sampled content may be held in memory in the gateway process, redacted, for the duration of scoring.
