# Phase 10d — kind smoke test (closes Phase 10): kickoff scoping

Status: design only. No code until you sign off. "continue" = accept the recommendations below.

## What this phase proves

Phases 10a–10c claim three things that no test has yet exercised on a real cluster:
SIGTERM through the kubelet drains inside the derived 60 s grace; a rolling update with
`maxUnavailable 0` drops no requests; a pod that loses Redis leaves the Service endpoints without
being restarted. 10d runs the Helm chart in a `kind` cluster in CI and asserts those behaviours.
It adds no application code.

## Grounded in the current repo (main adf6dda)

- `helm.yml` already lints, renders and kubeconform-validates; its header names this phase as the next step.
- Gateway provider base URLs are env-driven (`OPENAI_BASE_URL` etc.), and `deploy/mock-providers` already exists with `chaos.py`, so no real provider keys are needed.
- Probes `/startupz`, `/readyz`, `/livez` and the drain metric exist (10a). The chart derives `terminationGracePeriodSeconds` (45 + 5 + 10 = 60).
- Redis is external to the chart, so the test deploys its own.

## Decisions (recommended option first)

| # | Decision | Recommendation | Alternative and trade-off |
| --- | --- | --- | --- |
| D1 | Cluster | `kind` v0.33.0 via `helm/kind-action`, 1 control-plane + 3 workers, matrix of node images 1.34.11 and 1.37.0 (the oldest and newest prebuilt for that kind release) | One version: halves CI time, but the chart claims `kubeVersion >=1.27` and only 1.34+ images are published for this kind |
| D2 | Redis in the test | Plain single-pod standalone Redis 8 Deployment | Sentinel in kind: heavier and already covered by the 10b chaos test against real Sentinel |
| D3 | Images | `docker build` gateway and mock-providers, `kind load docker-image`, new `ci/values-kind.yaml` sets `image.repository` | A registry: more moving parts, and the project publishes no image yet |
| D4 | Load generator | In-cluster pod hitting the Service, results read from its logs | `kubectl port-forward`: reaches one pod only and breaks when that pod is deleted, which would invalidate S1–S3 |
| D5 | Scenarios | S1 rolling update under load, S2 single pod delete (SIGTERM via kubelet), S3 node drain respecting the PDB, S4 Redis scaled to 0 (readiness gating) | Fewer scenarios: faster, but S2 and S4 are the two behaviours 10a and 10c depend on most |
| D6 | CI placement | New `kind.yml`, same path filters as `helm.yml` plus `workflow_dispatch`, 20 min timeout, not a required check until two green runs | Add to `helm.yml`: slows every chart PR |
| D7 | Test home | `tests/e2e/test_kind_smoke.py`, excluded from default collection, run only by `kind.yml` with `REQUIRE_KIND=1` | Inline shell in the workflow: no unit-testable assertions |

## Assertions per scenario

- S1: zero failed requests during `helm upgrade` with a changed pod annotation; all three pods replaced; never fewer than 3 ready.
- S2: deleted pod exits 0 within 60 s; `gen_ai` drain metric increments on that pod; zero client-visible failures.
- S3: `kubectl drain` evicts one gateway pod at a time (PDB holds); zero failed requests.
- S4: with Redis at 0, `/readyz` returns 503 and pods leave the endpoints; `/livez` stays 200; restart count stays 0; requests get clean 503s; traffic recovers after Redis returns.

## Not covered, on purpose

- NetworkPolicy enforcement: kind's default CNI (kindnet) does not enforce policies, so the chart's policy is rendered but not tested. Enforcement needs Calico or Cilium, a larger change.
- HPA scaling (needs metrics-server), ServiceMonitor (needs Prometheus Operator CRDs), Sentinel failover through the chart.
- Real providers, production sizing, multi-node-pool scheduling.

## Risks and what I cannot verify

- This sandbox has no Docker or helm, so I can write and statically test the workflow, values file and test script, but cannot run kind here. The first green `kind.yml` run is the confirmation, the same position as `helm.yml` in 10c.
- Timing assertions (60 s grace, zero drops) are the most likely to need a first-run tune on a 4-vCPU runner. I will make thresholds explicit constants and print timings on failure.
- Seeding a team and API key for the load pod needs the existing demo-seed path; I will confirm its interface when I build.

## Deliverables on sign-off

`.github/workflows/kind.yml`, `deploy/helm/llm-gateway/ci/values-kind.yaml`, `tests/e2e/test_kind_smoke.py`, static unit tests for the workflow and values file (added to `test_ci_workflows.py`/`test_helm_chart.py`), `docs/PHASE10D_IMPLEMENTATION_GUIDE.md`. Changed files only, plus the PHASE10D_SIGNOFF checklist.
