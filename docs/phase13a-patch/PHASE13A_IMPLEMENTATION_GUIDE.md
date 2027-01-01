# Phase 13a: reads and metrics for the admin console

Backend groundwork for the console. No sign-in (13b) and no screens (13c) yet. `app/resilience`,
`app/ratelimit`, `app/providers` and `app/core/pricing.py` are unchanged.

## Apply

1. Unzip over a checkout of `main` at `e8d3579`. The zip holds only new and changed files.
2. `pip install -r requirements-dev.txt` (no new runtime dependencies), then `pytest -q` and `ruff check .`.
3. Deploy as usual. The image already copies `app/`, which now includes `app/console/`.
4. Read "Behaviour changes" before upgrading anything that calls the admin API.

## Patch 1 (1 January 2027), on `main` at `eb82afc`

Unzip over the checkout, then run `git rm app/console/assets/console.css` (a zip cannot delete a file).

| Fix | Why |
|---|---|
| A broken stream counts only as `stream_error` | it was also counted as `success`, so links summed to more than one outcome |
| Failure-rate query includes `stream_error` | broken streams were missing from the failure rate |
| Placeholder stylesheet moved to `app/console/console.css` | under `assets/` it was cached for a year with no hash in its name |
| `ruff` moved to `requirements-dev.txt`; comments restored | the Dockerfile installs `requirements.txt`, so the linter shipped in the image |

CI is unchanged and still installs `ruff` unpinned.

## Behaviour changes

| Call | Before | Now |
|---|---|---|
| Admin route with no `X-Gateway-Admin-Key` | 422 | 401, same body as a wrong key |
| `PATCH /admin/tiers/{t}` adding an unresolvable id | 200, link skipped at runtime | 422 `unknown_model_id` |
| `PATCH /admin/tiers/{t}` adding a model with no price | 200, spend billed as $0 | 422 `unpriced_model` |
| `PATCH /admin/pricing/{m}` with `"cache_read_per_million": null` | ignored | removes the cache rate |
| Any `/admin` response | cacheable | `Cache-Control: no-store` |

## New endpoints

| Route | Returns |
|---|---|
| `GET /admin/teams`, `/admin/teams/{id}` | team limits and flags; never the key hash or system prompt prefix |
| `GET /admin/orgs` | every org's caps |
| `GET /admin/meta` | canary, shadow and eval settings, configured providers, Grafana link |
| `GET /console/*` | static files; a placeholder page until 13c |

Canary detail and the shadow report now have response models, so they appear in OpenAPI and the 13c client
can be generated from it.

## New metrics

| Metric | Labels |
|---|---|
| `gen_ai_provider_attempts_total` | route, provider, model, outcome |
| `gen_ai_provider_attempt_duration_seconds` | provider, model, outcome, mode |
| `gen_ai_team_request_duration_seconds` | team_id, status |

- One attempt is one chain link tried, with one outcome. Retries inside a link do not add attempts.
- `outcome`: `success`, `error`, `skipped_open`, `stream_error` (a stream that started, then broke).
- A streamed link is counted when the stream ends, so a long stream shows up late, and one cut off by a
  killed pod is not counted. A client that disconnects counts as `success`: the provider did not fail.
- `route` is the tier name, or `direct` when the client named a `provider:model`.
- For `mode="stream"` the duration is time to first chunk. It is recorded then, so a stream that breaks
  later is still in the duration histogram's `success` series.
- Provider failure rate:
  `sum by (provider) (rate(gen_ai_provider_attempts_total{outcome=~"error|stream_error"}[5m])) / sum by (provider) (rate(gen_ai_provider_attempts_total{outcome=~"success|error|stream_error"}[5m]))`

## Why it is built this way

- **Wrappers, not edits to the router.** The router already reports every outcome to the circuit breaker and
  health tracker. Wrapping those two objects counts attempts with `app/resilience` untouched. The cost: the
  wrappers depend on those two method signatures, which the new tests pin.
- **A second team histogram, not a `team_id` label on the existing one.** Adding the label would multiply
  team by provider by model series and change what existing dashboards query. A `status` label was added
  beyond the design so the console can chart successful requests alone.
- **The circuit gauge is re-read every 10 s.** Each instance used to set it only for links it had routed to.
  The loop reads state and never claims the half-open probe.
- **Only newly added tier links are validated.** Checking the whole chain would block reordering it after a
  provider key is removed.
- **A priced name must match exactly or continue with `-`.** Billing matches by prefix, which would also
  accept `gpt-5.6-solx`. Ollama stays open: any local model name is accepted, typos included.

## Adding a model that has no price yet

A tier now refuses it, and `PATCH /admin/pricing` cannot create rows. Add the row to `config/pricing.yaml`
(used by new installs) and to the running Redis (checked against a live gateway):

```bash
redis-cli HSET pricing_config:openai:NEW input_per_million 1.0 output_per_million 2.0
redis-cli SADD pricing_config:__index__ openai:NEW
redis-cli PUBLISH gateway:pricingconfig:changed openai:NEW
```

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `CONSOLE_ENABLED` | `true` | serve `/console` |
| `CONSOLE_DIR` | `app/console` | folder served |
| `GRAFANA_URL` | unset | link returned by `/admin/meta` |
| `CIRCUIT_GAUGE_REFRESH_SECONDS` | `10` | `0` turns the refresh off |

## Operating notes

- `/console` is reachable by anyone who can reach the gateway. The files hold no data. Set
  `CONSOLE_ENABLED=false`, or block the path at the ingress, if that is not wanted.
- Compose now keeps 45 days of Prometheus data so a calendar month can be charted. Plan the disk.
- Helm: `serviceMonitor.enabled` stays `false` because it needs the Prometheus Operator CRDs. Turn it on, or
  scrape `/metrics` your own way, and set retention on your Prometheus to at least 45 days.
- The console's Content-Security-Policy refuses inline scripts and styles. The 13c build has to comply.
- The new series start at zero on deploy. Nothing is backfilled.
