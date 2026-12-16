# Phase 10d — kind smoke test: implementation guide

Closes Phase 10. No application code changed: the protected surfaces and all of `app/` are byte-identical to main.

## What it proves

`helm.yml` (10c) proves the chart renders. `kind.yml` (10d) proves it behaves on a real cluster:

| Scenario | Action | Asserts |
| --- | --- | --- |
| S1 rolling update | `helm upgrade` with a changed pod annotation | every pod replaced; availableReplicas never < 3; zero lost requests; retried share <= 10% |
| S2 pod delete | `kubectl delete pod` (SIGTERM via the kubelet) | pod gone in >= preStop (5 s) and < grace-5 (55 s); uvicorn logged a graceful shutdown; zero lost requests |
| S3 node drain | `kubectl drain` of the gateway node holding most pods | availableReplicas never < 2 (PDB); drain succeeds; zero lost requests |
| S4 Redis outage | Redis scaled to 0 then 1 | pods go NotReady, `/livez` 200, `/readyz` 503, zero restarts; the load generator sees the outage; traffic recovers cleanly |

A request is "lost" only if it still fails after the load generator's retries (503 and transport errors, up to 3 attempts, Retry-After capped at 1 s; 4xx and other 5xx are never retried). The share that needed a retry is reported and bounded, so retries cannot hide a bad rollout.

## Files (all new unless marked)

- `.github/workflows/kind.yml`: matrix of two pinned node images, kind v0.33.0 via `helm/kind-action`, diagnostics on failure, timing report in the job summary. `REQUIRE_KIND=1` so it cannot skip.
- `.github/workflows/helm.yml` (changed): also runs `tests/unit/test_kind_smoke_assets.py`, because its helm render test needs helm and `REQUIRE_HELM=1` lives there.
- `deploy/kind/`: `kind-config.yaml` (1 control-plane + 3 workers; one `infra`, two `gateway`), `values-kind.yaml`, `manifests/` (namespace, Redis with AOF + PVC, mock providers, load generator).
- `scripts/kind_smoke_up.sh`: build, `kind load`, install; refuses non-kind contexts. The workflow runs it with `bash`, so the file mode does not matter.
- `tests/e2e/`: `test_kind_smoke.py` (scenarios), `loadgen.py` (in-cluster client), `analysis.py` (pure log windowing).
- `tests/unit/test_kind_smoke_assets.py` (29 tests): loadgen retry contract, analysis, and cross-file consistency (workflow, kind config, values, manifests, script, test constants).

## Design choices and why

- **Load runs inside the cluster.** `kubectl port-forward` pins to one pod and dies when it is deleted.
- **Infra and gateway nodes are separate.** Draining a node that also held Redis would turn the PDB test into an outage test.
- **Redis has AOF and a PVC.** Without them, S4 would restart into an empty Redis and test "no teams", not recovery.
- **The drain budget is the chart's real one.** `values-kind.yaml` does not override `drain.*`; S2's bounds are read from `values.yaml`.
- **`pullPolicy: Never`.** A missing `kind load` fails loudly instead of pulling something else.
- **NetworkPolicy off.** kindnet does not enforce it, so a passing run would say nothing about it.
- **Safety.** The test needs `KIND_SMOKE=1` and refuses any kubectl context not named `kind-*`.

## Running locally

```bash
kind create cluster --name llm-gateway-smoke --config deploy/kind/kind-config.yaml
scripts/kind_smoke_up.sh
KIND_SMOKE=1 pytest tests/e2e/test_kind_smoke.py -v      # report: kind-smoke-report.txt
```

## Tuning knobs (top of `tests/e2e/test_kind_smoke.py`)

`RETRIED_FRACTION_MAX`, `READY_FLIP_TIMEOUT`, `RECOVERY_TIMEOUT`, `SETTLE_SECONDS`, `MIN_LOAD_FRACTION`, `LOAD_RPS` (must equal the loadgen manifest's RPS; a unit test enforces it). Every failure message prints the measured numbers.

## Deviations from the scoping doc

- S2 checks uvicorn's graceful-shutdown log lines and pod-gone timing instead of a drain metric: a deleted pod's metrics are gone, and its own log is the surviving evidence.
- `values-kind.yaml` lives in `deploy/kind/`, not `deploy/helm/llm-gateway/ci/`, so `helm.yml`'s loop and `test_helm_chart.py`'s fixtures are untouched.

## Not covered

NetworkPolicy enforcement, HPA (no metrics-server), ServiceMonitor, Sentinel through the chart (10b covers Sentinel), real providers, open SSE streams across a drain (covered by the 10a in-process tests).
