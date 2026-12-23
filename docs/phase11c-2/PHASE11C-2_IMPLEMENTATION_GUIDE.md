# Phase 11c-2 — Judge calibration and cache audit (implementation guide)

Builds on 11c-1 (alerts). Decisions F6b, F7, F8 in `PHASE11C_KICKOFF_SCOPING.md`.
Two offline tools you run yourself, one admin record, one gauge, one alert. **No labelled data ships
with the gateway and none is ever captured by it**: you curate the files; only aggregates leave your machine.

## What changed

| Area | File | Change |
|---|---|---|
| Stats | `app/quality/stats.py` (new) | Wilson interval, Cohen's kappa + seeded bootstrap CI, Spearman, Rogan-Gladen corrected bad-rate with a 95% interval carrying calibration-set uncertainty |
| Record | `app/quality/calibration.py` (new) | `CalibrationIn/Record`, verdict logic, `status_for`, `CalibrationStore` (Redis key `eval:calibration`, refreshed every 60s on every pod) |
| Judge | `app/quality/judge.py` | `RUBRIC_HASH` (changes when the rubric wording changes; bump `RUBRIC_VERSION` for parser changes) |
| API | `app/api/admin_quality.py` | `PUT/GET /admin/evals/calibration`; `GET /admin/evals` gains `judge_bad_rate` (observed, and corrected once a matching calibration exists); audited |
| Metric | `app/observability/metrics.py` | gauge `gen_ai_eval_judge_calibrated` (1 only for a `usable` record matching the deployed judge model and rubric) |
| Wiring | `app/main.py` | `app.state.calibration` created and started in the lifespan, closed on shutdown |
| Tool | `evals/calibrate.py` (new) | `python -m evals.calibrate validate|run` |
| Tool | `evals/cache_audit.py` (new) | `python -m evals.cache_audit` |
| Data | `evals/data/cache_pairs_seed.jsonl`, `calibration_labels.example.jsonl` | 60 synthetic pairs (30 paraphrase, 30 hard negatives in 4 categories); a 6-row format example |
| Alerts | `deploy/prometheus/quality.yml` | new `JudgeUncalibrated`; judge alert text now points at the gauge; **fix**: `SemanticCacheQualityGap` named a non-existent `SEMANTIC_CACHE_THRESHOLD`, now `CACHE_SIMILARITY_THRESHOLD` (a test now checks every env var named in alert text exists) |
| Rule tests | `deploy/prometheus/tests/quality_test.yml` | updated text; two new cases for `JudgeUncalibrated` |
| Integration | `tests/integration/test_cache_real_redis.py` | +2: Redis score scale vs the audit's assumption; real-embedder separation on the seed pairs |

## Judge calibration (F7, F8)

1. Write a labels file (JSONL): `{"id","prompt","response","human":"good"|"bad"|1..5,"provider"?,"category"?}`.
   Redact it yourself. Aim for **at least 30 per class, ideally ~100 total**, covering your real routes and
   including bad answers of the kinds you care about. 1-2 ratings = bad, 4-5 = good, 3 = ambiguous (excluded).
2. `python -m evals.calibrate validate --labels labels.jsonl`
3. `python -m evals.calibrate run --labels labels.jsonl --base-url http://localhost:8000 --api-key $EVAL_JUDGE_API_KEY --judge-model <same as EVAL_JUDGE_MODEL> --save-scores scores.jsonl`
   Scores each item 3x through the gateway as the judge team (spends `system-eval` budget; content is redacted and
   capped like production). Re-analyse for free with `--scores scores.jsonl`.
4. Read the report: sensitivity/specificity with Wilson intervals, kappa with bootstrap CI, cutoff sweep, repeat
   consistency, length bias, same-provider split, and a **proposed verdict**:
   `usable` (kappa lower bound >= 0.6 and sensitivity/specificity lower bounds >= 0.7), `trend_only`
   (kappa lower bound >= 0.4), else `not_usable`. These cut-offs are my proposal, not a standard
   (constants at the top of `app/quality/calibration.py`). Below 30 per class it refuses a verdict (exit 1).
5. `... --record --admin-key $GATEWAY_ADMIN_KEY --label-source "hand-labelled 2026-12"` sends only the 2x2
   table, kappa interval, judge model and rubric hash. The **server recomputes the verdict** from the counts.
6. `GET /admin/evals/calibration` shows `status`: `calibrated`, `trend_only`, `not_usable`, `stale_model`,
   `stale_rubric` or `none`. Changing `EVAL_JUDGE_MODEL` or the rubric makes the record stale (gauge to 0) until you recalibrate.
7. With a matching record, `GET /admin/evals` adds `judge_bad_rate`: observed vs Rogan-Gladen corrected rate with a 95% interval.
   It is withheld when the judge is near chance (sensitivity + specificity - 1 < 0.1).

`bad` is fixed at judge score <= 0.25 everywhere (alerts, service, calibration); a record at another cutoff is rejected.

## Cache audit (F6b)

`python -m evals.cache_audit --pairs pairs.jsonl [--duplicate-rate 0.1] [--target-precision 0.99] [--current-threshold 0.97]`

Embeds each pair with the gateway's own FastEmbed model, sweeps thresholds, prints recall (hit rate), false-positive
rate with Wilson CI, precision re-weighted to your assumed duplicate rate, and a proposed `CACHE_SIMILARITY_THRESHOLD`
(lowest meeting the target) marked `supported` or `weak`. It also warns if your current threshold is below the proposal and
shows wrong-answer hits by pair category. **Read the `weak` warning**: at a 10% duplicate rate a 99% precision target needs a
false-positive rate near 0.1%, which 30-60 negatives cannot demonstrate (it prints how many it would take).
The seed pairs are generic and synthetic: use them to learn the tool, then supply ~100 pairs from your domain
(30+ hard negatives). Set `--duplicate-rate` from your traffic.

## Apply

1. Copy the files over the repo; no new dependencies. `docker compose up -d` (new rule text loads on Prometheus restart/reload).
2. `JudgeUncalibrated` (warning) will fire after an hour of judge scoring until a usable calibration is recorded: expected.
3. Run the two tools when you have data. Neither runs in CI.

## Tests

909 passed / 37 skipped x3 on top of main bdccb8f (822/35 + 87 new; the 2 added skips are the Redis 8 / FastEmbed
integration tests). New files: `test_eval_stats.py` (14), `test_judge_calibration.py` (24), `test_evals_calibrate.py` (28),
`test_evals_cache_audit.py` (19); `test_quality_rules.py` gains 3. 19/19 deliberate breakages caught.

## NOT verified here

- **Real judge agreement and real thresholds**: no human labels and no embedding model reachable from the sandbox
  (Hugging Face blocked), so both tools ran only on synthetic data and injected similarities. Their numbers say nothing about your system until you feed them yours.
- **Redis score scale**: the audit assumes the VSIM score is (1+cos)/2. The new integration test checks this against real Redis 8 in the `cache-real-redis` CI job; if it fails, fix `to_scale`.
- `quality_test.yml` additions and `JudgeUncalibrated` PromQL: first run is the `Prometheus rules` job.
- The judge prompt in `evals.calibrate` goes through the live gateway; I tested it against a mocked endpoint, not a real model.
