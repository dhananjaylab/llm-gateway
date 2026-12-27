# Phase 12c sign-off

## Verified (sandbox)
- On main cb783d4 + this delivery: 1041 passed / 37 skipped, three runs, no
  flakiness; ruff check/format clean; `evals validate` ok (5 suites, 23 cases).
- Protected surfaces (`app/resilience`, `app/ratelimit`, `app/providers`, `app/core/pricing.py`) byte-identical.
- Mutation check (baseline green first): every behavioural mutant caught except one equivalent mutant
  (recording `disconnected` at the disconnect break: the terminal chunk is never fed at that point, so the capture is
  incomplete either way; kept as a defensive line).
- Real gaps found by the tests and fixed: a raising capture hook would have failed the client stream (now isolated);
  streams ending in an upstream error or cancellation were not counted as skipped (now counted once, in `finally`).

## NOT verified
- Real providers' streaming shapes beyond the fake adapters; real judge agreement.
- Grafana panel 19 rendering. No alert was added, so `quality.yml` and promtool cases are unchanged.
- `route_report` against a live Redis (fakeredis only) and against real shadow data volumes.
- SonarCloud (new-code ratings; findings not visible to me).

## Needs your decision
1. `EVAL_STREAM_CAPTURE_CHARS` default of 16000 chars: keep, or size from your real streamed answer lengths.
2. Still open from Phase 12: candidate pair and tier, `system-shadow` budget, consent to mirror prompts to the
   candidate's provider, `CanaryRolledBack` recipient, first canary route/weight.
