# Phase 11b — Sign-off checklist

Verified by me (sandbox):
- [x] Full suite 774 passed / 35 skipped x3 on current main (5bc61a6) + the 11a patch, zero flakes (695/35 on main as-is); ruff check + format clean
- [x] 19/19 mutations of the new logic caught (opt-in, loop guard, redaction, caps, boost, hooks, judge mapping, persistence)
- [x] Live run vs a real gateway (Redis 7 + mock providers): 3/3 sampled, heuristics on /admin/evals and /metrics, judge call spent `system-eval` budget, judge traffic not scored, judge reply unparsable (mock) -> `judge_bad_output` counted, no content in logs or any Redis key, clean shutdown
- [x] Protected surfaces identical to main; sampled `observe()` ~0.15 ms, non-opted-in ~0.0001 ms (microbenchmark)

Needs you:
- [ ] CI green on the PR (gateway-evals was already green on main)
- [ ] Provision `system-eval` with a real budget and a judge model from a different family than your traffic
- [ ] Confirm the redaction limits (email/SSN/US phone only) are acceptable for the opted-in teams
- [ ] Pick opt-in teams; start at 2% and watch `gen_ai_eval_dropped_total` and the judge spend
- [ ] Real judge quality is unverified: scores are a drift signal until 11c calibration
