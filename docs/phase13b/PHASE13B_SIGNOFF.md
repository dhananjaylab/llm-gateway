# Phase 13b sign-off

## Verified (sandbox)
- On `main` `034149c` + this delivery: 1256 passed / 44 skipped, three runs (before: 1097 / 44).
  `ruff check` and `ruff format --check` clean, `pip check` clean.
- Protected surfaces (`app/resilience`, `app/ratelimit`, `app/providers`, `app/core/pricing.py`) unchanged.
- 159 new tests. 24 deliberate breaks in the sign-in and access code: 22 caught at first, two tests added,
  then all caught.
- Live run in Chromium against Keycloak 26.8.4, `redis-server`, Prometheus 3.17.0 and the mock providers:
  67 checks (both roles, refusal, sign-out here and at Keycloak, team change and account disable reaching a
  live session, all 12 queries over all 5 ranges). With refresh-token rotation on, 60 parallel requests
  across 5 re-checks all succeeded.
- Independent review of the sign-in code: no path found for a team lead to read another team's data.
  Fixed from it and from fuzzing: a session without a refresh token was never re-checked; concurrent
  re-checks could sign a user out with rotation on; Redis errors answered 500; some public URLs broke
  sign-out; a malformed sign-in cookie answered 500; `next` accepted `..`.

## NOT verified
- `docker compose` with the sign-in file (no Docker here). The realm file was imported into a
  locally run Keycloak, not the container.
- Helm: the chart was changed but not rendered.
- The integration suite (44 skipped), Sentinel mode, real providers, https with a real certificate.
- Providers other than Keycloak. Load. SonarCloud.

## Needs your decision
1. Session limits: 30 minutes idle, 8 hours at most, re-check every 5 minutes. Keep?
2. `orgs`, `health` and `circuits` are operator only. Should a team lead see gateway health?
