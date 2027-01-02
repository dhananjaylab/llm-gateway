# Phase 13b: console sign-in, roles and the console API

People sign in to `/console` with Keycloak (or another OpenID Connect provider) and read gateway data
through `/console/api`. Operators read everything the console offers; a team lead reads only their own
teams. Everything added here is read-only, and `/admin` works as before with the admin key.

Sign-in is **off until `CONSOLE_OIDC_ISSUER` is set**.

![Sign-in and reads](phase13b-signin.png)

## Apply
Unzip over `main` at `034149c`, then `pip install -r requirements-dev.txt` (adds `joserfc`).
`requirements.txt` also drops `ruff` again and restores its comments: that part of the 13a patch had not
reached `main`.

## Try it locally
```bash
docker compose -f docker-compose.yml -f docker-compose.signin.yml up -d --build
```
Open http://localhost:8000/console. Password for each account: `demo-console-pass`.

| Account | Result |
|---|---|
| `demo-operator` | operator |
| `demo-lead` | team lead of `data-science` |
| `demo-visitor` | refused (no role) |

Then try `/console/api/teams`, `/console/api/metrics` and `/console/api/metrics/team_spend?range=1h`
in the same browser. The passwords and client secret in this file are public: development only.

## Set up your own Keycloak
Use `deploy/keycloak/llm-gateway-realm.json` as the reference, but do not import it into production
as it stands (it has demo users and a localhost redirect).

1. Client `gateway-console`: confidential, standard flow only, PKCE `S256`, refresh tokens on.
2. Redirect URI: `<CONSOLE_PUBLIC_URL>/console/api/auth/callback`.
3. Client roles `operator` and `team-lead`, with a "User Client Role" mapper that puts them in the
   **ID token** as `resource_access.${client_id}.roles` (Keycloak does not do this by default).
4. A "Group Membership" mapper: claim `groups`, full path, in the ID token.
5. Groups `/teams/<team_id>`, named exactly like the gateway's team ids.

## Gateway settings
| Setting | Default | Meaning |
|---|---|---|
| `CONSOLE_OIDC_ISSUER` | unset | Turns sign-in on |
| `CONSOLE_OIDC_CLIENT_SECRET` | unset | Required. Keep it in your Secret |
| `CONSOLE_PUBLIC_URL` | unset | Required. The address users type, no path |
| `CONSOLE_OIDC_CLIENT_ID` | `gateway-console` | |
| `CONSOLE_OIDC_INTERNAL_URL` | unset | Provider address for server-side calls, if different |
| `CONSOLE_SESSION_IDLE_SECONDS` | 1800 | |
| `CONSOLE_SESSION_MAX_SECONDS` | 28800 | |
| `CONSOLE_SESSION_RECHECK_SECONDS` | 300 | How soon a disabled account loses access |
| `CONSOLE_PROMETHEUS_URL` | unset | Unset: trend routes answer 503 |

Both URLs must be https, except on localhost. A wrong setup stops the gateway at startup.

**Helm:** put the non-secret settings in `config:`, the client secret in your Secret. If Keycloak or
Prometheus is in the cluster or not on port 443, set `networkPolicy.consoleEgress.namespaces` (or
`cidrs`), otherwise the NetworkPolicy blocks the calls.

## Who can read what
| `/console/api/…` | Operator | Team lead |
|---|---|---|
| `session`, `metrics` | yes | yes |
| `teams`, `limits/{team}`, `budgets/{team}`, `cache/stats/{team}` | all | own teams |
| `audit` | all | own teams: limits, budget, cache purge, shadow and eval changes |
| `metrics/{name}` | all 12 queries | the 8 per-team ones, own teams |
| `meta`, `tiers`, `pricing`, `health`, `circuits`, `orgs`, `routing/…`, `evals…` | yes | 403 |

Ranges: `1h`, `6h`, `24h` (default), `7d`, `30d`. A route added to `/admin` later is not visible in the
console until it is added to `app/api/console_api.py`.

## Why it is built this way
- **The gateway holds the tokens** (backend-for-frontend). The browser gets a random cookie that scripts
  cannot read; Redis stores only its hash.
- **Sign-in state is a signed cookie, not Redis**, so the unauthenticated login route cannot fill Redis.
- **`joserfc` instead of Authlib.** We keep our own state and sessions, so only token verification was
  needed; `joserfc` is the library Authlib itself uses for it. The claim checks are in `oidc.py`.
- **Re-check every 5 minutes** through the refresh token. A refused refresh ends the session. A session is
  never created without a refresh token, because it could not be re-checked.
- **Provider outage:** live sessions work for 5 more minutes, then answer 503 until it returns.
- **Timed polls must send `X-Console-Background: 1`**, or a forgotten tab never goes idle.
- **Writes** need `X-Console-Request: 1` and the console's own origin. The only one today is sign-out.
- **Named queries only.** No route accepts PromQL; the team filter is built from validated ids.

## Operating notes
- Anyone who can write to Redis can forge a session. Redis already holds your key hashes and config.
- Changing the client secret cancels sign-ins that are half-way; live sessions continue.
- Access logs contain the one-time `code` on the callback line. It is useless without the client secret
  and the PKCE verifier, and it expires once used.
- Trend values use `increase()`, which misses the first count of a series that has just appeared.
- A team lead's `/audit` call reads the whole audit stream (about 5000 entries) to filter it. Poll it
  sparingly; a per-team index is the fix if it shows up in latency.
- Role, team and account changes take up to `CONSOLE_SESSION_RECHECK_SECONDS` to apply.

## Tests
`tests/unit/test_console_signin.py` (sign-in, tokens, sessions), `test_console_api.py` (who reads what,
queries), `console_fakes.py` (fake provider and Prometheus).
