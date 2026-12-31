# Admin UI: where it is (2026-12-31)

Status: prototype signed off by DJ on 2026-12-30. Phase 13a (backend reads and metrics) built and delivered 2026-12-31, not yet merged.

## Phase 13a

- Delivery: llm-gateway-phase13a-changed-files.zip (31 files, on main e8d3579). Guide and sign-off are in docs/phase13a/.
- Checked: 1092 passed / 44 skipped (three runs), ruff clean, protected folders unchanged, live failover against real Redis and mock providers.
- Not checked: Docker image and compose, integration suite, real providers, Helm render, SonarCloud.
- Behaviour changes: missing admin key is 401; newly added tier links must resolve and have a price; a null cache rate clears it; /admin responses are no-store.
- Open for DJ: keep the unpriced-model rejection; keep /console on by default.

## Next

13b sign-in (Keycloak OIDC, sessions in Redis, team scoping), 13c read screens, 13d changes, 13e releases and quality.
Needed for 13b: Keycloak realm and client, and which claim carries a user's role and team.

## Design (revision 2)

- Clickable prototype, sample data: https://claude.ai/artifact/NtBbFLTWSyidXfQftPyc8G
- Specification: https://claude.ai/artifact/9SWPEYqTtDNhyyak3SCAuD, tab "Revision 2: live map" (flow, architecture diagram, metric gaps, sign-in, phases 13a-13e). The first tab holds the backend reads, visual rules and stack.
- DJ's choices: live routing map as home with a Ctrl K command bar; fixed commands, no model; trend history from Prometheus; platform operators and team leads as users.

## Earlier

- First design (19 screens, triage home) and the three "Futuristic directions" concepts: https://claude.ai/artifact/XLsmirsiEkDUsG7Lfe1Aor
