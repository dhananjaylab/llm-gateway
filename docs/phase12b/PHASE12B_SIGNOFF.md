# Phase 12b sign-off

## Verified (sandbox)
- On main 72b82c1 + this delivery: 999 passed / 37 skipped, three runs, no flakiness; ruff check/format clean.
- Protected surfaces byte-identical. `ROUTING_CANARY_ENABLED=false` leaves the chat path as before (existing suite unchanged).
- Mutation check (baseline green first): 24 of 24 mutants caught after adding tests for the 5 that first survived
  (quality gap using the point estimate / dropping the Newcombe margin, no rollback retry on a lost race,
  fallback-boosted sampling on canary arms, latency recorded for unserved requests).
- A real bug found by a strict test and fixed: the baseline arm's answers were being kept out of the cache too.

## NOT verified
- Real candidate quality or latency; real providers. Fake adapters only.
- Behaviour with multiple real gateway pods and Redis Sentinel failover (atomic rollback is tested with concurrent
  coroutines against fakeredis, not separate processes).
- The two new alerts under promtool (CI `prometheus-rules` is their first real run); Grafana panels.
- The 24 h minimum duration is reported (`min_duration_met`) but not enforced: promotion is manual.
- SonarCloud (failing on new-code rating before this phase; findings not visible to me).

## Needs your decision
1. Who receives `CanaryRolledBack` (it is a `warning` in the existing quality group).
2. Candidate pair, route and starting weight for a first real canary; whether `ROUTING_CANARY_MAX_WEIGHT` 10% is right.
3. Whether tier-chain candidates should also be checked against teams' `allowed_models` (currently not, by design).
