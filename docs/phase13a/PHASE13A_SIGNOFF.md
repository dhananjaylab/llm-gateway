# Phase 13a sign-off

## Verified (sandbox)
- On main `e8d3579` + this delivery: 1092 passed / 44 skipped, three runs, no flakiness (before: 1034 / 44);
  `ruff check` clean.
- Protected surfaces (`app/resilience`, `app/ratelimit`, `app/providers`, `app/core/pricing.py`) byte-identical.
- 58 new tests. 9 existing assertions changed from 422 to 401 (missing admin header).
- Mutation check: 12 deliberate breaks, all caught by the new tests.
- Live run (real `redis-server`, the repo's mock providers): with OpenAI forced to fail, `/metrics` showed
  5 `error`, then 3 `skipped_open` for OpenAI, Anthropic serving, and the circuit gauge at 2.

## NOT verified
- The Docker image build and `docker compose up` (no Docker daemon here), including the retention flag.
- The integration suite (44 skipped) and Sentinel mode.
- Real providers. The Helm chart was not rendered or changed.
- Load: the added per-request work is a few in-memory counters, not benchmarked.
- SonarCloud.

## Needs your decision
1. `unpriced_model` rejection goes a step past "reject unknown ids". Keep it, or warn only.
2. `/console` on by default. Keep, or default off until 13c.
3. For 13b: the Keycloak realm and client, and which claim carries a user's role and team.
