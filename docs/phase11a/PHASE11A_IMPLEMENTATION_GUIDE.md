# Phase 11a — Offline eval harness (implementation guide)

## What it is
A deterministic regression suite that drives a **running** gateway + the mock providers and asserts routing, policy, cache and fallback behaviour. It answers "did a change alter what the gateway does?" before any production content is involved. `app/` is unchanged.

## Layout
| Path | Purpose |
|---|---|
| `evals/schema.py` | Strict YAML suite schema (unknown keys rejected), capability gating, `{{run_id}}` / `{{case_id}}` substitution |
| `evals/checks.py` | Pure assertions: status, served model/provider, cache hit/miss, error type/chain, content, JSON validity, latency, upstream payload |
| `evals/runner.py` | Preflight, team-cap raise + restore, per-case chaos set + clear, capability detection |
| `evals/report.py` | Baseline compare (regression / new failure / dropped / improved), Markdown + JSON output |
| `evals/cli.py` | `python -m evals validate | list | run` |
| `evals/suites/*.yaml` | routing (5), policy (5), cache_exact (4), fallback (5), cache_semantic (4, never run in CI) |
| `evals/baseline.json` | Last blessed result per case |
| `deploy/mock-providers/recorder.py` + `main.py` | Additive: `GET /_requests`, `POST /_requests/reset` record what each provider received (needed to assert policy prefix and PII redaction) |
| `deploy/evals/docker-compose.evals.yml` | Gateway env for the run: cache on, semantic off, health probes off |
| `.github/workflows/evals.yml` | CI job (push to main / PR with path filters / manual) |

## Run it locally
```bash
docker compose -f docker-compose.yml -f deploy/evals/docker-compose.evals.yml up -d --build --wait redis mock-providers gateway
export GATEWAY_ADMIN_KEY=dev-admin-key-change-me
python -m evals validate
python -m evals run --has cache --require cache,request_recorder --baseline evals/baseline.json
```
Exit codes: `0` gate OK, `1` regression / new failure / dropped case (or any failure with no baseline), `2` config or connectivity error.

After an intended behaviour change: `python -m evals run ... --update-baseline` (refuses to record failures unless `--accept-failures`), then commit `evals/baseline.json`.

## Adding a case
Add it to a suite YAML (`id` is `^[a-z0-9][a-z0-9_-]*$`; use `{{run_id}}` in prompts so cache cases never collide across runs), run `python -m evals validate`, then `--update-baseline`.

## Behaviour worth knowing
- The runner temporarily raises the eval team's rpm/tpm caps and (if a selected suite needs it) turns on `semantic_cache_enabled`; both are restored in `finally`. Chaos is cleared after every case.
- A suite whose capabilities are missing is **skipped**, unless named in `--require`, in which case the run exits 2 (CI cannot go green by silently skipping the cache).
- A failing step stops its case.

## Deviations from the scoping doc
1. `cache_semantic` exists but is **not enabled in CI**: it needs Redis 8 + FastEmbed and its expectations are uncalibrated.
2. A small additive mock change (request recorder) was required to assert the policy prefix and redaction.
3. The runner toggles the per-team cache flag through the admin API.
4. Latency retries dropped: checks are deterministic, tolerance 0.

## Not covered
Judge/LLM scoring (11b), online sampling, alerts (11c). Quality of model output is not evaluated; the mock returns fixed text.
