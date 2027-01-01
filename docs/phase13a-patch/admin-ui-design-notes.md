# Admin UI: where it is (2027-01-01)

Status: prototype signed off by DJ on 2026-12-30. Phase 13a merged to main (PR #172, `eb82afc`) and validated. A small 13a patch was delivered on 2027-01-01, not yet merged. 13b has not started: waiting for DJ's go-ahead on the layout below.

## Phase 13a

- Validation of `eb82afc`: 1092 passed / 44 skipped, ruff clean, protected folders unchanged, live failover against real Redis and mock providers.
- Patch 1 (`llm-gateway-phase13a-patch1.zip`, 12 files, plus `git rm app/console/assets/console.css`): a broken stream counts once, as `stream_error`; failure-rate query includes it; placeholder stylesheet no longer cached for a year; `ruff` moved to `requirements-dev.txt`.
- Patch checked: 1097 passed / 44 skipped, ruff clean. A mid-stream break is covered by unit tests only (the mock providers cannot produce one).
- Not checked: Docker image and compose, integration suite, real providers, Helm render.
- SonarCloud on PR #172 passed the gate with 21 new issues, not yet read.

## Decisions (2027-01-01)

- Unpriced models stay rejected. `/console` stays on by default.
- Keycloak is not set up yet: Claude proposes it and adds a local one to docker-compose.
- Keycloak client roles for operator and team lead; Keycloak groups for team membership.
- Team leads get a read-only view of their own team. The admin key stays for scripts.

## 13b proposal (awaiting go-ahead)

- Realm `llm-gateway`; confidential client `gateway-console`, authorization code with PKCE.
- Client roles `operator` and `team-lead`, mapped into the ID token. Neither role: refused.
- Groups `/teams/<team_id>` through a Group Membership mapper, claim `groups`, added to the ID token.
- Redirect URI `<gateway>/console/api/auth/callback`.
- Sessions in Redis; HttpOnly, Secure, SameSite=Lax cookie; 30 minutes idle, 8 hours maximum.
- `/console/api` is read only in 13b, with named Prometheus queries and the team filter applied by the gateway.
- Local Keycloak 26.8.x in docker-compose with a dev-only realm. Authlib 1.10.0 (1.9.1 or later is needed for security fixes).

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser
    participant G as Gateway /console/api
    participant K as Keycloak (realm llm-gateway)
    participant R as Redis
    participant P as Prometheus
    B->>G: GET /auth/login
    G->>R: store state, nonce, PKCE verifier
    G-->>B: redirect to Keycloak
    B->>K: user signs in
    K-->>B: redirect to /auth/callback with code
    B->>G: GET /auth/callback
    G->>K: exchange code (client secret + PKCE)
    K-->>G: ID token with roles and groups
    G->>R: create session
    G-->>B: HttpOnly session cookie
    B->>G: GET a screen's data (cookie)
    G->>R: load session
    Note over G: operator sees all teams<br/>team-lead sees own teams, read only
    G->>P: named query, team filter added by the gateway
    G-->>B: only the rows this role may see
    Note over B,G: Scripts keep using /admin<br/>with the admin key
```

## Later phases

13c read screens, 13d changes, 13e releases and quality.

## Design (revision 2)

- Clickable prototype, sample data: https://claude.ai/artifact/NtBbFLTWSyidXfQftPyc8G
- Specification: https://claude.ai/artifact/9SWPEYqTtDNhyyak3SCAuD, tab "Revision 2: live map" (flow, architecture diagram, metric gaps, sign-in, phases 13a-13e). The first tab holds the backend reads, visual rules and stack.
- DJ's choices: live routing map as home with a Ctrl K command bar; fixed commands, no model; trend history from Prometheus; platform operators and team leads as users.

## Earlier

- First design (19 screens, triage home) and the three "Futuristic directions" concepts: https://claude.ai/artifact/XLsmirsiEkDUsG7Lfe1Aor
