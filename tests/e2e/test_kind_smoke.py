"""
Phase 10d: kind smoke test -- the Helm chart on a real cluster.

What this proves that nothing before it could (10a-10c claimed these; only a
cluster can confirm them):

  S1  a `helm upgrade` rolling update drops no request, and never has fewer
      than the replica floor available (RollingUpdate maxUnavailable 0).
  S2  deleting a pod sends SIGTERM through the kubelet: the preStop sleep runs,
      uvicorn shuts down gracefully (not SIGKILLed at the grace period), and no
      request is lost.
  S3  `kubectl drain` of a node respects the PDB (never < replicas-1 available)
      and loses no request.
  S4  Redis going away flips readiness (pods leave the Service) WITHOUT a
      restart, liveness stays 200, and traffic recovers when Redis returns.

How "no request lost" is measured: an in-cluster load generator
(tests/e2e/loadgen.py) retries 503s and transport errors like a sane client of
this gateway (Retry-After is part of the drain contract). A request counts as
lost only if it still fails after the retries. The share of requests that
needed a retry is reported too, and bounded, so the retries cannot hide a
pathological rollout.

Run only against a kind cluster: it requires KIND_SMOKE=1 and refuses any
kubectl context that is not `kind-*`, so a developer's real cluster can never
be touched by accident. REQUIRE_KIND=1 (set by kind.yml) turns "not enabled"
into a failure, so a green CI run means the scenarios really ran.

Thresholds are named constants below because the timing ones are the first
thing to tune on a real runner; every failure message prints the measured
numbers.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import pytest
import yaml

from tests.e2e.analysis import parse_records, window_stats

_ROOT = Path(__file__).resolve().parents[2]
_CHART = _ROOT / "deploy" / "helm" / "llm-gateway"
_KIND_VALUES = _ROOT / "deploy" / "kind" / "values-kind.yaml"

_ENABLED = os.environ.get("KIND_SMOKE") == "1"
if os.environ.get("REQUIRE_KIND") == "1" and not _ENABLED:
    raise RuntimeError("REQUIRE_KIND=1 but KIND_SMOKE=1 is not set: the kind scenarios must run, not skip")

pytestmark = pytest.mark.skipif(
    not _ENABLED,
    reason="set KIND_SMOKE=1 (and have a kind cluster) to run; REQUIRE_KIND=1 makes this a failure",
)

CONTEXT = os.environ.get("KIND_CONTEXT", "kind-llm-gateway-smoke")
NS = "llm-gateway-smoke"
RELEASE = "gw"
ADMIN_KEY = "smoke-admin-key"  # deploy/kind/values-kind.yaml secrets.data.GATEWAY_ADMIN_KEY
REPLICAS = 3

# --- derived from the chart, never hand-copied (so a chart change cannot drift from the test) ---
_DRAIN = yaml.safe_load((_CHART / "values.yaml").read_text())["drain"]
PRESTOP_SECONDS = float(_DRAIN["preStopSleepSeconds"])
GRACE_SECONDS = float(_DRAIN["timeoutSeconds"] + _DRAIN["preStopSleepSeconds"] + _DRAIN["marginSeconds"])

# --- tunables (first-run tuning lives here) ---
LOAD_RPS = 25.0  # must match deploy/kind/manifests/loadgen.yaml RPS
SETTLE_SECONDS = 6  # extra window after a disruption ends
STEADY_TIMEOUT = 240
RETRIED_FRACTION_MAX = 0.10  # share of requests allowed to need a retry during a disruption
READY_FLIP_TIMEOUT = 45  # readiness period 5 s x failureThreshold 2, plus slack
RECOVERY_TIMEOUT = 150
MIN_LOAD_FRACTION = (
    0.4  # a window must carry >= 40% of the nominal request count, else the test proved nothing
)

REPORT = Path(os.environ.get("KIND_SMOKE_REPORT", "kind-smoke-report.txt"))


# ----------------------------------------------------------------- helpers


def kubectl(
    *args: str, ns: bool = True, check: bool = True, timeout: float = 120
) -> subprocess.CompletedProcess:
    cmd = ["kubectl", "--context", CONTEXT] + (["-n", NS] if ns else []) + list(args)
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and proc.returncode != 0:
        raise AssertionError(f"{' '.join(cmd)} failed ({proc.returncode}): {proc.stderr.strip()[:800]}")
    return proc


def kjson(*args: str) -> dict:
    return json.loads(kubectl(*args, "-o", "json").stdout)


def report(line: str) -> None:
    print(line)
    with REPORT.open("a") as fh:
        fh.write(line + "\n")


def wait_until(predicate, *, timeout: float, interval: float = 1.0, what: str):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"timed out after {timeout:.0f}s waiting for: {what} (last value: {last!r})")


def gateway_pods() -> list[dict]:
    items = kjson(
        "get", "pods", "-l", f"app.kubernetes.io/name=llm-gateway,app.kubernetes.io/instance={RELEASE}"
    )["items"]
    pods = []
    for item in items:
        conds = {c["type"]: c["status"] for c in item["status"].get("conditions", [])}
        statuses = item["status"].get("containerStatuses", [])
        pods.append(
            {
                "name": item["metadata"]["name"],
                "node": item["spec"].get("nodeName"),
                "ready": conds.get("Ready") == "True",
                "restarts": sum(s.get("restartCount", 0) for s in statuses),
                "deleting": item["metadata"].get("deletionTimestamp") is not None,
            }
        )
    return pods


def deploy_status() -> dict:
    status = kjson("get", "deploy", RELEASE)["status"]
    return {
        k: status.get(k, 0) for k in ("replicas", "readyReplicas", "availableReplicas", "updatedReplicas")
    }


def stable() -> bool:
    st = deploy_status()
    pods = gateway_pods()
    return (
        st["replicas"] == REPLICAS
        and st["readyReplicas"] == REPLICAS
        and st["updatedReplicas"] == REPLICAS
        and len(pods) == REPLICAS
        and all(p["ready"] and not p["deleting"] for p in pods)
    )


def load_records() -> list[dict]:
    return parse_records(kubectl("logs", "deploy/loadgen", "--tail=-1", timeout=120).stdout)


def exec_http_code(pod: str, path: str) -> str:
    out = kubectl(
        "exec",
        pod,
        "--",
        "curl",
        "-s",
        "-o",
        "/dev/null",
        "-w",
        "%{http_code}",
        f"http://localhost:8000{path}",
        check=False,
        timeout=30,
    )
    return out.stdout.strip()


class AvailableSampler:
    """Samples Deployment availableReplicas once a second; keeps the minimum."""

    def __init__(self) -> None:
        self.min_available = 10**6
        self.samples = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.min_available = min(self.min_available, deploy_status()["availableReplicas"])
                self.samples += 1
            except Exception:  # sampling must never break the scenario
                pass
            self._stop.wait(1.0)

    def __enter__(self) -> "AvailableSampler":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._thread.join(timeout=10)


def assert_carried_load(stats, duration: float, what: str) -> None:
    expected = duration * LOAD_RPS
    assert stats.total >= expected * MIN_LOAD_FRACTION, (
        f"{what}: only {stats.total} requests in {duration:.0f}s (expected ~{expected:.0f}); "
        "the load generator was not carrying traffic, so a zero-failure result would be vacuous"
    )


# ----------------------------------------------------------------- fixtures


@pytest.fixture(scope="module", autouse=True)
def stack():
    if not CONTEXT.startswith("kind-"):
        raise RuntimeError(f"refusing to run against non-kind context {CONTEXT!r}")
    wait_until(stable, timeout=STEADY_TIMEOUT, interval=3, what="gateway deployment stable at 3 ready")
    # The seeded demo team's caps (100 rpm) would 429 the load generator.
    # Raise them through the real admin API.
    code = kubectl(
        "exec",
        f"deploy/{RELEASE}",
        "--",
        "curl",
        "-s",
        "-o",
        "/dev/null",
        "-w",
        "%{http_code}",
        "-X",
        "PATCH",
        "http://localhost:8000/admin/limits/data-science",
        "-H",
        f"X-Gateway-Admin-Key: {ADMIN_KEY}",
        "-H",
        "Content-Type: application/json",
        "-d",
        json.dumps({"rpm_cap": 1_000_000, "tpm_cap": 1_000_000_000}),
    ).stdout.strip()
    assert code == "200", f"could not raise the demo team's limits (admin PATCH returned {code})"
    REPORT.write_text(
        f"kind smoke: grace={GRACE_SECONDS:.0f}s preStop={PRESTOP_SECONDS:.0f}s rps={LOAD_RPS:.0f}\n"
    )
    yield


@pytest.fixture()
def steady():
    """Cluster at 3 ready pods and the load generator seeing clean traffic, before every scenario."""
    wait_until(stable, timeout=STEADY_TIMEOUT, interval=3, what="deployment stable before scenario")
    time.sleep(SETTLE_SECONDS)
    now = time.time()
    stats = window_stats(load_records(), now - SETTLE_SECONDS - 4, now - 2)
    assert stats.total > 0, "load generator produced no requests before the scenario"
    assert stats.final_failed == 0, f"traffic was not clean BEFORE the scenario: {stats.describe()}"


# ---------------------------------------------------------------- scenarios


def test_s1_rolling_update_drops_nothing(steady):
    old = {p["name"] for p in gateway_pods()}
    rev = str(int(time.time()))
    t0 = time.time()
    with AvailableSampler() as sampler:
        subprocess.run(
            [
                "helm",
                "--kube-context",
                CONTEXT,
                "upgrade",
                RELEASE,
                str(_CHART),
                "--namespace",
                NS,
                "-f",
                str(_KIND_VALUES),
                "--set-string",
                f"podAnnotations.smokeRev={rev}",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
        kubectl("rollout", "status", f"deploy/{RELEASE}", "--timeout=300s", timeout=330)
        wait_until(stable, timeout=STEADY_TIMEOUT, interval=2, what="all replicas replaced and ready")
    time.sleep(SETTLE_SECONDS)
    t1 = time.time()
    stats = window_stats(load_records(), t0, t1)
    new = {p["name"] for p in gateway_pods()}
    report(
        f"S1 rolling update: {t1 - t0:.0f}s, min available={sampler.min_available} "
        f"({sampler.samples} samples), {stats.describe()}"
    )
    assert old.isdisjoint(new), "rollout did not replace every pod"
    assert sampler.min_available >= REPLICAS, (
        f"availability dipped to {sampler.min_available} during the rollout"
    )
    assert_carried_load(stats, t1 - t0, "S1")
    assert stats.final_failed == 0, f"S1 lost requests: {stats.describe()}"
    assert stats.retried_fraction <= RETRIED_FRACTION_MAX, f"S1 needed too many retries: {stats.describe()}"


def test_s2_pod_delete_drains_through_the_kubelet(steady):
    victim = next(p["name"] for p in gateway_pods() if p["ready"])
    with tempfile.NamedTemporaryFile("w+", suffix=".log", delete=False) as fh:
        follower = subprocess.Popen(
            ["kubectl", "--context", CONTEXT, "-n", NS, "logs", "-f", victim],
            stdout=fh,
            stderr=subprocess.STDOUT,
        )
        log_path = fh.name
    time.sleep(1)
    t0 = time.time()
    try:
        kubectl(
            "delete",
            "pod",
            victim,
            "--wait=true",
            f"--timeout={int(GRACE_SECONDS) + 30}s",
            timeout=GRACE_SECONDS + 60,
        )
        elapsed = time.time() - t0
        try:
            follower.wait(timeout=15)
        except subprocess.TimeoutExpired:
            follower.kill()
    finally:
        if follower.poll() is None:
            follower.kill()
    log_text = Path(log_path).read_text()
    wait_until(stable, timeout=STEADY_TIMEOUT, interval=2, what="replacement pod ready")
    time.sleep(SETTLE_SECONDS)
    stats = window_stats(load_records(), t0, time.time())
    report(
        f"S2 pod delete: gone in {elapsed:.1f}s (preStop {PRESTOP_SECONDS:.0f}s, "
        f"grace {GRACE_SECONDS:.0f}s), {stats.describe()}"
    )
    assert elapsed >= PRESTOP_SECONDS, (
        f"pod vanished in {elapsed:.1f}s, before the {PRESTOP_SECONDS:.0f}s preStop sleep could run"
    )
    assert elapsed < GRACE_SECONDS - 5, (
        f"pod took {elapsed:.1f}s to go: it was probably SIGKILLed at the {GRACE_SECONDS:.0f}s grace period"
    )
    assert "Application shutdown complete" in log_text and "Finished server process" in log_text, (
        "uvicorn did not log a graceful shutdown; tail of the pod log:\n" + log_text[-1500:]
    )
    assert_carried_load(stats, time.time() - t0, "S2")
    assert stats.final_failed == 0, f"S2 lost requests: {stats.describe()}"


def test_s3_node_drain_respects_the_pdb(steady):
    pods = gateway_pods()
    per_node: dict[str, int] = {}
    for p in pods:
        per_node[p["node"]] = per_node.get(p["node"], 0) + 1
    node = max(per_node, key=per_node.get)
    t0 = time.time()
    try:
        with AvailableSampler() as sampler:
            drain = kubectl(
                "drain",
                node,
                "--ignore-daemonsets",
                "--delete-emptydir-data",
                "--timeout=240s",
                ns=False,
                check=False,
                timeout=300,
            )
            wait_until(stable, timeout=STEADY_TIMEOUT, interval=2, what="3 ready replicas after the drain")
    finally:
        kubectl("uncordon", node, ns=False, check=False)
    time.sleep(SETTLE_SECONDS)
    t1 = time.time()
    stats = window_stats(load_records(), t0, t1)
    report(
        f"S3 node drain ({node}, {per_node[node]} gateway pod(s)): {t1 - t0:.0f}s, "
        f"min available={sampler.min_available} ({sampler.samples} samples), {stats.describe()}"
    )
    assert drain.returncode == 0, f"kubectl drain failed: {drain.stderr.strip()[:800]}"
    assert sampler.min_available >= REPLICAS - 1, (
        f"PDB violated: availability dipped to {sampler.min_available}"
    )
    assert_carried_load(stats, t1 - t0, "S3")
    assert stats.final_failed == 0, f"S3 lost requests: {stats.describe()}"


def test_s4_redis_outage_flips_readiness_without_restarts(steady):
    before = {p["name"]: p["restarts"] for p in gateway_pods()}
    t_out = time.time()
    kubectl("scale", "deploy/redis", "--replicas=0")
    try:
        wait_until(
            lambda: all(not p["ready"] for p in gateway_pods()),
            timeout=READY_FLIP_TIMEOUT,
            interval=1,
            what="every gateway pod to go NotReady while Redis is down",
        )
        t_flip = time.time()
        codes = {
            p["name"]: (exec_http_code(p["name"], "/livez"), exec_http_code(p["name"], "/readyz"))
            for p in gateway_pods()
        }
        during = wait_until(
            lambda: (
                stats
                if (stats := window_stats(load_records(), t_flip, time.time())).final_failed > 0
                else None
            ),
            timeout=45,
            interval=1,
            what="load generator to log a failed request during the Redis outage",
        )
    finally:
        kubectl("scale", "deploy/redis", "--replicas=1")
    kubectl("rollout", "status", "deploy/redis", "--timeout=180s", timeout=200)
    wait_until(
        stable, timeout=RECOVERY_TIMEOUT, interval=2, what="all gateway pods Ready again after Redis returned"
    )
    t_rec = time.time()
    time.sleep(SETTLE_SECONDS + 4)
    after = window_stats(load_records(), t_rec + 2, time.time() - 1)
    pods_after = {p["name"]: p["restarts"] for p in gateway_pods()}
    report(
        f"S4 redis outage: NotReady after {t_flip - t_out:.0f}s, probes (livez,readyz)={codes}, "
        f"during: {during.describe()}; after recovery: {after.describe()}"
    )
    assert all(live == "200" for live, _ in codes.values()), f"liveness must not depend on Redis: {codes}"
    assert all(ready == "503" for _, ready in codes.values()), f"readiness must report the outage: {codes}"
    assert pods_after == before, (
        f"a Redis outage must not restart or replace gateway pods: before={before} after={pods_after}"
    )
    assert during.final_failed > 0, "the load generator never saw the outage, so the scenario proved nothing"
    assert after.total > 0 and after.final_failed == 0, f"traffic did not recover cleanly: {after.describe()}"
