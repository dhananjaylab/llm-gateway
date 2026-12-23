# Phase 11c-2 sign-off checklist

- [ ] CI green: pytest, ruff, `Prometheus rules` (new `JudgeUncalibrated` cases), cache-real-redis
- [ ] `cache-real-redis`: `test_redis_similarity_score_is_the_zero_to_one_cosine_scale...` passed (if not, the audit's `--scale redis` default is wrong)
- [ ] `cache-real-redis` log shows the real-embedder audit report on the seed pairs (run with `-s`)
- [ ] `GET /admin/evals/calibration` returns `status: none` on a fresh stack; `gen_ai_eval_judge_calibrated` is 0 in /metrics
- [ ] Curate the labels file (>= 30 bad and >= 30 good), run `evals.calibrate run`, review, then `--record`
- [ ] After recording: status `calibrated` (or accept `trend_only`), gauge 1, `JudgeUncalibrated` clears
- [ ] Curate ~100 domain cache pairs (30+ hard negatives), run `evals.cache_audit` with your duplicate rate, decide on `CACHE_SIMILARITY_THRESHOLD`
- [ ] Decide whether the verdict thresholds (kappa 0.6 / 0.4, rates 0.7) suit how you will use the judge
