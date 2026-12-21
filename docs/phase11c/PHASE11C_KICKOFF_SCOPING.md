# Phase 11c kickoff: quality alerts, cache audit, judge calibration

Status: design only. No code until you sign off. "continue" = accept recommendations F1–F9 as written.
Diagram: `PHASE11C_ARCHITECTURE.png` (source `.mmd`).

## 0. Validation of Phase 11b on main (9b06f8d, PR #144)

Main is byte-identical to my verified 11b + 11a-patch tree. Fresh clone: 774 passed / 35 skipped, ruff check and format clean, `evals validate` ok (5 suites, 23 cases), protected surfaces (`app/resilience`, `app/ratelimit`, `app/providers`, `app/core/pricing.py`) identical to before Phase 11. CI on that commit (public check-runs API): pytest, ruff, Helm, Sentinel chaos, cache-real-redis, gateway-evals, both image builds green; SonarCloud failed (not investigated); kind 1.34 / 1.37 and the live-stack suite were still running when I looked, so I have no result for them. Not verified: real judge quality.

## 1. What 11c must do, and what constrains it

11b made scores exist. 11c makes them *actionable and trustworthy*: (1) alert when quality really drops, without paging on noise; (2) tell you whether the semantic cache is returning wrong answers; (3) tell you whether the judge deserves to be believed.

Carried-over constraints: the gateway never persists content (E2) and never blocks a request (E8). So 11c's alerts run on **scores only**, and anything needing content (calibration labels, cache pairs) is an **offline tool fed by files you supply**.

## 2. What the research changes (sources at the end)

- **Judge accuracy must be measured, then corrected for.** A judge's raw pass-rate is biased by its own error. The Rogan–Gladen-style correction with a confidence interval needs sensitivity and specificity from a human-labelled set, and the interval widens sharply if the judge is near chance (denominator `q0 + q1 − 1`).
- **How many labels.** I simulated it (balanced classes, judge agrees 85%): kappa 0.63 with 95% bootstrap CI **[0.39, 0.84] at n=50**, 0.70 [0.55, 0.84] at n=100, 0.69 [0.59, 0.79] at n=200. With only ~10% bad examples, n=50 gives ~5 bad ones and CI [0.23, 0.78]. **I earlier said "about 50"; that only rules out a bad judge. Ask is now 100, with at least 30 in each class.**
- **Alerting on small samples.** A naive "bad-rate > T" rule on a healthy system (true rate = T/2) false-alarms **17.5%** of evaluations at n=30 (T=5%); a rule on the Wilson *lower bound* does it **0.65%**. The price is power, shown below.
- **Thresholds from repeated baselines, not a rolling average**: freeze the accepted baseline so a slow degradation is not absorbed into it; keep an absolute floor; treat missing scores as a freshness signal, never as passes.
- **Semantic-cache precision depends on the duplicate rate and the domain.** Offline similarity benchmarks do not transfer; validate the threshold on domain-representative pairs. Monitoring a cache's wrong-answer rate without labels is an open problem, so the label-free proxy below is a signal, not a measurement.

Detectable shift for the Wilson alert (bad-rate that must be *observed* before it fires), by samples in the window:

| Threshold T | n=30 | n=100 | n=300 | n=1000 |
| --- | ---: | ---: | ---: | ---: |
| 2% | 10.0% | 5.0% | 3.7% | 2.9% |
| 5% | 13.3% | 10.0% | 7.7% | 6.4% |
| 10% | 23.3% | 16.0% | 13.7% | 11.9% |

Read it as: at 2% sampling you need roughly 5,000 requests per route per window to get n=100. Low-traffic routes will not alert, by design; the dashboard will show their n so that is visible, not silent.

## 3. Proposed split

| Sub-phase | Delivers | Blocked on you? |
| --- | --- | --- |
| 11c-1 | Alert + recording rules (`deploy/prometheus/quality.yml`), two small metric additions, Grafana Quality dashboard, `promtool` CI job and rule unit tests, label-free cache-quality proxy | No |
| 11c-2 | `python -m evals.calibrate`, `python -m evals.cache_audit`, a scores-only calibration record behind `/admin/evals`, calibration-gated judge alerts | Yes: ~100 labelled examples; domain cache pairs |

## 4. Decisions (recommended option first)

| # | Decision | Recommendation | Alternative and trade-off |
| --- | --- | --- | --- |
| F1 | Split | 11c-1 then 11c-2 | One phase: bigger review, and the alerts would wait on your labelling effort |
| F2 | Alert statistic | Wilson lower bound on the bad fraction, with a minimum n of 30, 1h window confirmed by a 6h window | Fixed threshold + `for:`: simpler, but 17% false alarms at n=30 (above) |
| F3 | What is "bad" and severity | Binary scorers: score 0. Judge: score ≤ 0.25 (1–2 of 5). Defaults: format 5%, truncation 10%, json_validity 5%, refusal 15%. **All `warning`, none page** until two weeks of real data show the noise level; thresholds live in one editable block of constants | Page immediately: you would be paging on numbers nobody has calibrated |
| F4 | Metric changes in `app/` | Add label `sampled_for` (base / fallback / semantic_cache_hit) to `gen_ai_eval_score`; add counter `gen_ai_eval_scored_total{team_id}`. Both only touch `service.py` and `metrics.py`; 11b is new, so no dashboard depends on the old label set | Leave as is: you lose "is quality worse when we fall back?" and the semantic-hit comparison, because boosted sampling would mix populations |
| F5 | Judge baseline | Frozen per-route constants you set after about 7 days of data (alert fires on `lower bound > baseline + 0.10`); no baseline for a route means no judge alert for it | Rolling `offset 7d` baseline: zero setup but absorbs slow degradation |
| F6 | Cache false-positive audit | Both: (a) online proxy alert when the bad-rate of `semantic_cache_hit` samples exceeds fresh (`base`) samples by a statistically significant 0.05; (b) offline `cache_audit` sweep on labelled pairs that proposes a `CACHE_SIMILARITY_THRESHOLD` for a target precision (default 99%), including re-weighting to your assumed duplicate rate | Offline only: cannot see drift. Online only: cannot choose a threshold |
| F7 | Where calibration labels come from | You supply a JSONL file of prompt / response / human label you curate (synthetic or hand-redacted). The gateway never captures content for this | Admin "capture N redacted pairs to a local file": convenient, but breaks E2 and adds a retention surface; I advise against |
| F8 | Calibration record | `evals.calibrate --record` PUTs an aggregate-only summary (n, kappa + CI, sensitivity, specificity, verdict) to `PUT /admin/evals/calibration`, bound to (judge model, rubric hash). `GET /admin/evals` then adds the Rogan–Gladen *corrected* bad-rate with its CI; a gauge `gen_ai_eval_judge_calibrated` goes to 0 whenever the model or rubric changes, and judge alerts are annotated "uncalibrated: trend only" until it is 1 | Docs only: calibration silently goes stale when someone edits the rubric |
| F9 | Verifying the PromQL | Same approach as `test_slo_rules.py` (rules parsed from YAML and simulated in Python) **plus** a CI job running `promtool check rules` and `promtool test rules` with synthetic series | Python simulation only: cannot prove the PromQL parses or aggregates as intended |

## 5. 11c-1 alert catalogue (new file `deploy/prometheus/quality.yml`)

Recording rules: per (route, model, provider, scorer, sampled_for) the bad count `k` and total `n` over 1h and 6h (`le="0.0"` bucket for binary scorers, `le="0.25"` for the judge), then the Wilson lower bound. Per-scorer thresholds are constant series (`gateway:quality_bad_threshold{scorer=…}`) joined with `on(scorer)`, so changing a threshold is one edit.

| Alert | Fires when | Severity |
| --- | --- | --- |
| `QualityHeuristicBadRateHigh` | Wilson lower bound (1h and 6h) above the scorer's threshold, n ≥ 30 | warning |
| `QualityJudgeBadRateHigh` | Judge bad-rate lower bound above route baseline + 0.10 | warning, "uncalibrated" annotation until 11c-2 |
| `QualityFallbackGap` | Bad-rate on `sampled_for=fallback` exceeds `base` for the same route by more than 0.05 at 95% confidence | warning |
| `SemanticCacheQualityGap` | Same test for `semantic_cache_hit` vs `base`; annotation points at `CACHE_SIMILARITY_THRESHOLD` and the offline audit | warning |
| `EvalScoringStalled` | A team scored in the last 24h has traffic but zero scores for 1h | warning |
| `EvalDropRateHigh` | Dropped / (dropped + scored) above 20% for 30m, grouped by reason | warning |
| `EvalJudgeUnavailable` | `judge_unavailable` or `judge_bad_output` drops sustained (broken rubric parse or provider down) | warning |
| `EvalQueueSaturated` | Queue depth ≥ 80 (80% of the default `EVAL_QUEUE_MAX`) for 10m; constant must be kept in sync, as `alerts.yml` already notes for its own constants | warning |

Judge budget exhaustion is already covered by `TeamBudgetExhausted{team_id="system-eval"}`; the new alerts will not duplicate it.

Also in 11c-1: Grafana `quality.json` (bad-rate and n per route, judge mean by provider, fallback vs base, semantic-hit vs base, drops by reason, queue depth), registered in the existing dashboard provisioning, and a structure test like the other dashboards have.

## 6. 11c-2 tooling

**`python -m evals.calibrate run --labels labels.jsonl`**: reads `{id, prompt, response, human: good|bad (or 1–5), provider?, category?}`; scores every item with the *deployed* rubric (imports `build_prompt` / `parse_score`, so it cannot drift from production), through the gateway as `system-eval`, three repeats each. Reports: confusion matrix at the chosen cutoff and a cutoff sweep; sensitivity and specificity with Wilson intervals; Cohen's kappa with a seeded 1,000-resample bootstrap interval; Spearman if 1–5 labels; repeat-run consistency; length-bias check (correlation of response length with score within a human class); same-provider split when providers are given. Refuses to give a verdict on fewer than 30 per class and says why. Verdict proposal (no universal threshold exists, so these are mine to tune with you): `usable` if the kappa lower bound ≥ 0.6 and sensitivity/specificity lower bounds ≥ 0.7; `trend_only` if kappa lower bound ≥ 0.4; otherwise `not_usable`.

**`python -m evals.cache_audit --pairs pairs.jsonl`**: pairs of prompts labelled same-answer / different-answer, embedded with the gateway's own embedder, swept over thresholds 0.80–0.995: precision, recall and false-positive rate with Wilson intervals, per hard-negative category (negation, entity swap, number change, scope change). Prints the lowest threshold meeting the target precision and what it costs in hit rate, and warns if your current `CACHE_SIMILARITY_THRESHOLD` is below it. I will ship a ~60-pair synthetic seed set (30 paraphrases, 30 hard negatives) to demonstrate the tool; it is **not** a substitute for pairs from your domain.

## 7. How 11c will be verified, and what stays unverified

Verifiable here: all Python (statistics against known values and the simulations above), rule structure and the alert math by simulation, dashboard JSON, calibration record and gauge, mutation checks, three clean suite runs, protected-surface diff, CI additions.
Not verifiable here: real judge agreement (needs your labels and keys); real FastEmbed similarities (HuggingFace is blocked in my sandbox; the `cache-real-redis` CI job has the model, so the audit gets its integration test there); real alert noise (needs weeks of traffic); and `promtool`, because auto mode refused my attempt to extract it from the Prometheus 3.5.0 tarball already in the sandbox. If you approve that single action I will run `promtool check/test rules` locally; otherwise the new CI job is the first real check.

## 8. Risks

- Thresholds ship uncalibrated; hence warning-only and a two-week review before any paging.
- Judge alerts mean nothing until 11c-2 calibration; they are labelled that way.
- Series count: `gen_ai_eval_score` is route × model × provider × scorer × sampled_for × 7 series. Worst case roughly 10k on a large deployment, a few hundred on a typical one. If it grows, drop `model` from the alert recordings first.
- Sampling is per pod; the cap is not global, so a fleet of N pods can score up to N× the cap.

## 9. Inputs I need from you

1. **~100 labelled examples** (at least 30 good and 30 bad) as a JSONL you curate. Where will the prompts/responses come from? (F7)
2. **~100 cache pairs from your domain** with at least 30 hard negatives, or accept the synthetic seed set for now.
3. Alert routing: which Slack channel for `severity: warning` quality alerts.
4. Approve (or decline) extracting `promtool` from the sandbox's Prometheus tarball.
5. Which routes matter first, so baselines and the dashboard default to them.
Items 1, 2, 4 are not needed for 11c-1.

## What 11c-1 would deliver on sign-off

`deploy/prometheus/quality.yml`, rule tests, `promtool` CI job, `quality.json` dashboard, the two metric additions with tests, alertmanager routing for the new alerts, implementation guide and sign-off checklist. Protected surfaces untouched.

## Sources

- [How to Correctly Report LLM-as-a-Judge Evaluations](https://arxiv.org/html/2511.21140v3): bias-corrected rate and confidence interval from sensitivity/specificity.
- [Calibration set size for LLM-as-judge](https://dev.to/maya_andersson_dev/calibration-set-size-for-llm-as-judge-when-50-traces-is-enough-and-when-200-is-mandatory-d1d): class balance, minority-class sizing, Wilson intervals, binary criteria.
- [Setting LLM drift alert thresholds from repeated baseline evaluations](https://oneuptime.com/blog/post/2026-11-17-how-to-set-llm-drift-alert-thresholds-from-repeated-baseline-evaluations/markdown): frozen baselines, absolute floors, missing data as a freshness signal.
- [Closing the Operational Gap in Semantic Caching](https://arxiv.org/html/2606.19719): precision depends on duplicate rate; validate thresholds on domain data; label-free monitoring is open.
- Kappa and alert-power figures above are my own simulations (seeded; script in the session scratchpad), not from these sources.
