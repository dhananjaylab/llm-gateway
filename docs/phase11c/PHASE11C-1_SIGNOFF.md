# Phase 11c-1 sign-off checklist

- [ ] `Prometheus rules` workflow is green on the PR (first real run of the PromQL and `quality_test.yml`)
- [ ] If it fails on `alerts.yml` / `slo.yml`: pre-existing Phase 10 findings, fix separately
- [ ] pytest, ruff, helm, evals jobs green (SonarCloud was already failing on main before this phase)
- [ ] `docker compose up`: Prometheus shows the quality groups with no rule errors (Status → Rule health)
- [ ] Quality dashboard loads; with eval sampling on for one team, panels fill after ~1h
- [ ] Decide whether the quality warnings need their own Slack channel (default: `#llm-gateway-alerts`)
- [ ] Pick the routes to freeze judge baselines for (`quality_baselines.yml`), after a week of data
- [ ] Provide the 11c-2 inputs: ~100 labelled examples (≥30 per class), ~100 domain cache pairs (≥30 hard negatives)
