# Phase 11c-1 — Quality alerts (implementation guide)

Builds on Phase 11b (online scoring). Design and decisions F1–F9: `PHASE11C_KICKOFF_SCOPING.md`,
diagram `PHASE11C_ARCHITECTURE.png`. This part needs no input from you; 11c-2 (calibration and cache
audit) needs your labelled examples and cache pairs.

## What changed

| Area | File | Change |
|---|---|---|
| Metric | `app/observability/metrics.py` | `gen_ai_eval_score` gains label `sampled_for` (base / fallback / semantic_cache_hit); new counter `gen_ai_eval_scored_total{team_id}` |
| App | `app/quality/service.py` | `sampled_for(reasons)` helper (semantic hit wins over fallback); label passed on every score; `scored_total` incremented once per sample |
| Rules | `deploy/prometheus/quality.yml` | thresholds, recording rules (n, bad, ratio, Wilson lower bound, gap lower bound), 8 warning alerts |
| Rules | `deploy/prometheus/quality_baselines.yml` | hand-edited, frozen per-route judge baselines (only an inert example by default) |
| Rule tests | `deploy/prometheus/tests/quality_test.yml` | promtool unit tests |
| Wiring | `deploy/prometheus/prometheus.yml`, `docker-compose.yml` | load and mount the two new rule files |
| CI | `.github/workflows/prometheus-rules.yml` | promtool `check config`, `check rules` (alerts, slo, quality), `test rules` |
| Dashboard | `deploy/grafana/dashboards/quality.json` | 10 panels |
| Tests | `tests/unit/test_quality_rules.py` (new), `test_quality_scoring.py`, `test_alert_rule_syntax.py` | see below |
| Deps | `requirements.txt` | `promql-parser` (test-only, syntax check; test skips if absent) |

No change to alertmanager: all alerts are `severity: warning`, so they take the default receiver.
No Helm change (the chart ships a ServiceMonitor, not rules).

## The alerts

| Alert | Fires when (all need n ≥ 30 in the window) |
|---|---|
| `QualityHeuristicBadRateHigh` | Wilson lower bound of the base bad-rate > per-scorer threshold, in 1h and 6h |
| `QualityJudgeBadRateHigh` | judge lower bound > frozen route baseline + 0.10, in 1h and 6h; no baseline = no alert |
| `QualityFallbackGap` | fallback minus base bad-rate, lower bound > 0.05 (1h) and > 0 (6h) |
| `SemanticCacheQualityGap` | same, semantic-cache hits vs base, judge only |
| `EvalScoringStalled` | team scored in the last 24h, traffic > 0.01 req/s, nothing scored for 1h |
| `EvalDropRateHigh` | > 20% of samples dropped for reasons other than `rate_cap` and `judge_*`, 30m |
| `EvalJudgeUnavailable` | > 50% of judge calls dropped, 30m |
| `EvalQueueSaturated` | queue depth ≥ 80 for 10m |

Bad = score 0 for `format|truncation|json_validity|refusal` (`le="0.0"`), score ≤ 0.25 for the judge
(`le="0.25"`). Thresholds: format 5%, truncation 10%, json_validity 5%, refusal 15%.

## Apply

1. Copy the files over the repo (paths above are repo-relative). `pip install -r requirements.txt`.
2. `docker compose up -d prometheus`: it picks up the new rule files and mounts.
3. Prometheus UI → Alerts: the `llm-gateway-quality-*` groups are listed. With no traffic nothing fires.
4. Optional: set real judge baselines in `quality_baselines.yml` (see the file header), then reload
   Prometheus (`curl -X POST localhost:9090/-/reload` if `--web.enable-lifecycle` is on, otherwise restart).
5. Grafana → Dashboards → "LLM Gateway - Quality".

## Things to know

- **Label change.** Any saved query on `gen_ai_eval_score` that matched on its full label set now also has
  `sampled_for`. Queries that aggregate with `by (...)` are unaffected.
- **Constants live in two places.** The queue threshold (80) mirrors `EVAL_QUEUE_MAX` (default 100); rules
  cannot read app settings. A test pins them together for the default only.
- **Judge alerts are annotated as uncalibrated** until 11c-2 records a calibration.
- **Sample-size floor means silence is possible.** A route with fewer than 30 scored samples per hour yields
  no bound series and no alert. The dashboard panel "Scored samples per hour" shows who is below the floor.

## Tests

`tests/unit/test_quality_rules.py` (new, 39): structure and severities, thresholds, metric / label / bucket
existence against the code, dropped-reason names, dashboard series exist, promtool workflow wiring,
PromQL syntax parse of every expression (needs `promql-parser`), and the Wilson expression read out of the
YAML and evaluated in Python against an independent implementation (18 cases plus the sample floor).
`test_quality_scoring.py`: +4 tests (label mapping, per-population labels, per-sample scored counter, no count
without a score) and the three existing label assertions updated. `test_alert_rule_syntax.py`: `quality.json`
added to the dashboard check.

## NOT verified here

The authoring sandbox could not run `promtool` or a Prometheus. The PromQL has been syntax-parsed and its
arithmetic checked in Python, but vector matching (`group_left`, `and on (...)`) and the promtool unit tests
in `quality_test.yml` have **never been executed**; the new `Prometheus rules` workflow is their first run.
That workflow also runs `promtool check rules` on `alerts.yml` and `slo.yml` for the first time, so a failure
there may be pre-existing. Also unverified: the dashboard rendering in Grafana, and the exact annotation text
expected by `quality_test.yml` (a mismatch there is a test typo, not a rule bug).
