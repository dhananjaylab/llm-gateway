#!/usr/bin/env bash
# Phase 10d: build, load and install everything the kind smoke test needs.
# Used by .github/workflows/kind.yml and runnable locally:
#
#   kind create cluster --name llm-gateway-smoke --config deploy/kind/kind-config.yaml
#   scripts/kind_smoke_up.sh
#   KIND_SMOKE=1 pytest tests/e2e/test_kind_smoke.py -v
#
# It refuses to touch any kubectl context that is not a kind cluster.
set -euo pipefail

CLUSTER="${KIND_CLUSTER_NAME:-llm-gateway-smoke}"
CONTEXT="kind-${CLUSTER}"
NS="llm-gateway-smoke"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

case "$CONTEXT" in kind-*) ;; *) echo "refusing non-kind context: $CONTEXT" >&2; exit 2 ;; esac
kubectl config get-contexts "$CONTEXT" >/dev/null
K=(kubectl --context "$CONTEXT" -n "$NS")

echo "::group::build images"
docker build -t llm-gateway:kind "$ROOT"
docker build -t llm-gateway-mock-providers:kind "$ROOT/deploy/mock-providers"
echo "::endgroup::"

echo "::group::kind load"
kind load docker-image --name "$CLUSTER" llm-gateway:kind llm-gateway-mock-providers:kind
echo "::endgroup::"

echo "::group::dependencies (redis, mock-providers)"
kubectl --context "$CONTEXT" apply -f "$ROOT/deploy/kind/manifests/00-namespace.yaml"
kubectl --context "$CONTEXT" apply -f "$ROOT/deploy/kind/manifests/redis.yaml" -f "$ROOT/deploy/kind/manifests/mock-providers.yaml"
"${K[@]}" rollout status deploy/redis --timeout=180s
"${K[@]}" rollout status deploy/mock-providers --timeout=180s
echo "::endgroup::"

echo "::group::helm install gateway"
helm --kube-context "$CONTEXT" upgrade --install gw "$ROOT/deploy/helm/llm-gateway" \
  --namespace "$NS" -f "$ROOT/deploy/kind/values-kind.yaml" --wait --timeout 5m
echo "::endgroup::"

echo "::group::load generator"
"${K[@]}" create configmap loadgen-script --from-file=loadgen.py="$ROOT/tests/e2e/loadgen.py" \
  --dry-run=client -o yaml | "${K[@]}" apply -f -
kubectl --context "$CONTEXT" apply -f "$ROOT/deploy/kind/manifests/loadgen.yaml"
"${K[@]}" rollout status deploy/loadgen --timeout=120s
echo "::endgroup::"

echo "stack is up in namespace $NS (context $CONTEXT)"
