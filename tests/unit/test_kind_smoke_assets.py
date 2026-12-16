"""
Phase 10d: static tests for the kind smoke test's own assets.

The scenarios themselves (tests/e2e/test_kind_smoke.py) need a cluster and run
only in .github/workflows/kind.yml. What CAN be checked without one, and is
where a smoke test most often rots, is everything around them: the pure
analysis and load-generator logic, and the CONSISTENCY between the workflow,
the kind config, the values file, the manifests, the bring-up script and the
test's own constants (a wrong image tag or a mismatched key fails 20 minutes
into a CI run, not here).
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
import respx
import yaml

from tests.e2e.analysis import parse_records, window_stats

_ROOT = Path(__file__).resolve().parents[2]
_KIND = _ROOT / "deploy" / "kind"
_CHART = _ROOT / "deploy" / "helm" / "llm-gateway"
_E2E = _ROOT / "tests" / "e2e"
_E2E_SRC = (_E2E / "test_kind_smoke.py").read_text()
_SCRIPT = _ROOT / "scripts" / "kind_smoke_up.sh"


def _yaml(path: Path):
    return yaml.safe_load(path.read_text())


def _yaml_all(path: Path):
    return [d for d in yaml.safe_load_all(path.read_text()) if d]


def _e2e_const(name: str) -> float:
    m = re.search(rf"^{name}\s*=\s*([0-9_.]+)", _E2E_SRC, re.M)
    assert m, f"{name} not found in test_kind_smoke.py"
    return float(m.group(1).replace("_", ""))


def _deep_merge(base: dict, over: dict) -> dict:
    """Helm's values merge: maps merge recursively, everything else is replaced."""
    out = dict(base)
    for key, val in over.items():
        out[key] = (
            _deep_merge(out[key], val) if isinstance(val, dict) and isinstance(out.get(key), dict) else val
        )
    return out


def _load_loadgen():
    spec = importlib.util.spec_from_file_location("kind_loadgen", _E2E / "loadgen.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ------------------------------------------------------------- analysis


def test_parse_records_ignores_marker_garbage_and_partial_lines():
    text = "\n".join(
        [
            json.dumps({"event": "loadgen-start", "t": 1.0}),
            "not json at all",
            '{"t": 2.0, "ok": true, "attempts": 1, "status": 200, "err": null}',
            '{"t": 3.0, "ok": tru',  # torn line (log cut mid-write)
            "",
        ]
    )
    recs = parse_records(text)
    assert [r["t"] for r in recs] == [2.0]


def test_window_stats_uses_a_half_open_window_and_separates_retried_from_failed():
    recs = [
        {"t": 10.0, "ok": True, "attempts": 1, "status": 200, "err": None},
        {"t": 11.0, "ok": True, "attempts": 2, "status": 200, "err": None},  # retried, ok
        {"t": 12.0, "ok": False, "attempts": 3, "status": 503, "err": None},  # lost
        {"t": 13.0, "ok": False, "attempts": 3, "status": None, "err": "ConnectError"},  # lost
        {"t": 14.0, "ok": True, "attempts": 1, "status": 200, "err": None},  # t1 excluded
    ]
    s = window_stats(recs, 10.0, 14.0)
    assert (s.total, s.final_failed, s.retried) == (4, 2, 1)
    assert s.failures[(503, None)] == 1 and s.failures[(None, "ConnectError")] == 1
    assert s.retried_fraction == pytest.approx(0.25)
    assert (
        window_stats(recs, 100.0, 200.0).total == 0
        and window_stats(recs, 100.0, 200.0).retried_fraction == 0.0
    )


# ------------------------------------------------------------- loadgen retry contract

URL = "http://gw/v1/chat/completions"


async def _run(mod, respond):
    async def no_sleep(_):
        return None

    async with httpx.AsyncClient() as client:
        return await mod.run_request(client, URL, {}, {}, sleep=no_sleep)


def test_loadgen_retries_a_503_then_succeeds():
    mod = _load_loadgen()
    with respx.mock(assert_all_called=True) as router:
        router.post(URL).mock(
            side_effect=[httpx.Response(503, headers={"retry-after": "1"}), httpx.Response(200)]
        )
        rec = asyncio.run(_run(mod, None))
    assert rec["ok"] and rec["attempts"] == 2 and rec["status"] == 200


def test_loadgen_retries_a_transport_error():
    mod = _load_loadgen()
    with respx.mock() as router:
        router.post(URL).mock(side_effect=[httpx.ConnectError("refused"), httpx.Response(200)])
        rec = asyncio.run(_run(mod, None))
    assert rec["ok"] and rec["attempts"] == 2


@pytest.mark.parametrize("status", [400, 401, 403, 429, 500, 502])
def test_loadgen_never_retries_anything_but_503_and_transport_errors(status):
    """A 401/429/500 during a rollout is a real bug; retrying it would hide what the test exists to catch."""
    mod = _load_loadgen()
    with respx.mock() as router:
        route = router.post(URL).mock(return_value=httpx.Response(status))
        rec = asyncio.run(_run(mod, None))
    assert not rec["ok"] and rec["attempts"] == 1 and rec["status"] == status and route.call_count == 1


def test_loadgen_gives_up_after_max_attempts_and_reports_the_failure():
    mod = _load_loadgen()
    with respx.mock() as router:
        route = router.post(URL).mock(return_value=httpx.Response(503))
        rec = asyncio.run(_run(mod, None))
    assert not rec["ok"] and rec["attempts"] == mod.MAX_ATTEMPTS == route.call_count and rec["status"] == 503


def test_loadgen_caps_retry_after():
    mod = _load_loadgen()
    assert (
        mod._retry_delay(httpx.Response(503, headers={"retry-after": "120"})) == mod.RETRY_AFTER_CAP_SECONDS
    )
    assert mod._retry_delay(httpx.Response(503, headers={"retry-after": "garbage"})) == 0.2
    assert mod._retry_delay(None) == 0.2


# ------------------------------------------------------------- workflow


@pytest.fixture(scope="module")
def wf() -> dict:
    return _yaml(_ROOT / ".github" / "workflows" / "kind.yml")


def _job(wf):
    return wf["jobs"]["kind-smoke"]


def test_workflow_triggers_cover_the_things_the_smoke_test_depends_on(wf):
    triggers = wf.get("on", wf.get(True))
    for event in ("push", "pull_request"):
        paths = triggers[event]["paths"]
        for needed in (
            "deploy/helm/**",
            "deploy/kind/**",
            "Dockerfile",
            "app/lifecycle/**",
            "tests/e2e/**",
            ".github/workflows/kind.yml",
        ):
            assert needed in paths, f"{event} does not trigger on {needed}"
    assert "workflow_dispatch" in triggers
    assert wf["permissions"] == {"contents": "read"}


def test_workflow_matrix_pins_two_node_images_by_digest_and_label_matches(wf):
    include = _job(wf)["strategy"]["matrix"]["include"]
    assert len(include) == 2 and _job(wf)["strategy"]["fail-fast"] is False
    for entry in include:
        m = re.fullmatch(r"kindest/node:v(\d+\.\d+)\.\d+@sha256:[0-9a-f]{64}", entry["node_image"])
        assert m, f"node image must be tag + sha256 digest: {entry['node_image']}"
        assert m.group(1) == entry["k8s"], "matrix label disagrees with the node image version"
    assert len({e["k8s"] for e in include}) == 2


def test_workflow_cannot_skip_and_pins_the_kind_toolchain(wf):
    job = _job(wf)
    assert job["env"]["REQUIRE_KIND"] == "1" and job["env"]["KIND_SMOKE"] == "1"
    assert job["timeout-minutes"] <= 30
    kind_step = next(s for s in job["steps"] if s.get("uses", "").startswith("helm/kind-action@"))
    assert re.fullmatch(r"helm/kind-action@v\d+\.\d+\.\d+", kind_step["uses"]), (
        "pin kind-action to an exact version"
    )
    assert re.fullmatch(r"v\d+\.\d+\.\d+", kind_step["with"]["version"])
    assert kind_step["with"]["config"] == "deploy/kind/kind-config.yaml"
    assert kind_step["with"]["cluster_name"] == job["env"]["KIND_CLUSTER_NAME"] == "llm-gateway-smoke"
    helm_step = next(s for s in job["steps"] if s.get("uses", "").startswith("azure/setup-helm"))
    assert re.fullmatch(r"v\d+\.\d+\.\d+", helm_step["with"]["version"])


def test_workflow_runs_bringup_then_the_scenarios_and_dumps_diagnostics_on_failure(wf):
    steps = _job(wf)["steps"]
    runs = [s.get("run", "") for s in steps]
    up = next(i for i, r in enumerate(runs) if "scripts/kind_smoke_up.sh" in r)
    scen = next(i for i, r in enumerate(runs) if "tests/e2e/test_kind_smoke.py" in r)
    assert up < scen
    dump = next(s for s in steps if s.get("name") == "Dump diagnostics")
    assert dump["if"] == "failure()" and "logs" in dump["run"] and "events" in dump["run"]
    upload = next(s for s in steps if s.get("uses", "").startswith("actions/upload-artifact"))
    assert upload["if"] == "failure()"
    summary = next(s for s in steps if s.get("name") == "Publish the timing report")
    assert summary["if"] == "always()"


# ------------------------------------------------------------- kind config / values / manifests


def test_kind_config_labels_one_infra_and_two_gateway_workers():
    cfg = _yaml(_KIND / "kind-config.yaml")
    roles = [n["role"] for n in cfg["nodes"]]
    assert roles.count("control-plane") == 1 and roles.count("worker") == 3
    labels = [n.get("labels", {}).get("smoke-role") for n in cfg["nodes"] if n["role"] == "worker"]
    assert sorted(labels) == ["gateway", "gateway", "infra"]


def test_values_kind_satisfies_the_chart_schema_and_keeps_the_real_drain_budget():
    jsonschema = pytest.importorskip("jsonschema")
    values = _yaml(_KIND / "values-kind.yaml")
    # Helm validates the MERGED values (chart defaults + overrides), so the test must too.
    merged = _deep_merge(_yaml(_CHART / "values.yaml"), values)
    jsonschema.validate(merged, json.loads((_CHART / "values.schema.json").read_text()))
    assert values["autoscaling"]["enabled"] is False and values["replicaCount"] == 3
    assert values["image"]["pullPolicy"] == "Never", "a missing `kind load` must fail loudly"
    assert "drain" not in values, "the smoke test must assert the chart's REAL derived grace period"
    assert values["nodeSelector"] == {"smoke-role": "gateway"}
    assert values["fullnameOverride"] == "gw"
    for key in ("OPENAI_BASE_URL", "ANTHROPIC_BASE_URL", "OLLAMA_BASE_URL", "GEMINI_BASE_URL"):
        assert values["config"][key].startswith("http://mock-providers:9000/"), key
    assert values["config"]["HEALTH_CHECK_ENABLED"] == "false"


def test_images_tags_and_names_agree_across_values_manifests_and_script():
    values = _yaml(_KIND / "values-kind.yaml")
    gw_image = f"{values['image']['repository']}:{values['image']['tag']}"
    script = _SCRIPT.read_text()
    assert f"docker build -t {gw_image} " in script
    loadgen = _yaml_all(_KIND / "manifests" / "loadgen.yaml")[0]
    mock = _yaml_all(_KIND / "manifests" / "mock-providers.yaml")[0]
    lg = loadgen["spec"]["template"]["spec"]["containers"][0]
    mk = mock["spec"]["template"]["spec"]["containers"][0]
    assert lg["image"] == gw_image and lg["imagePullPolicy"] == "Never"
    assert mk["image"] == "llm-gateway-mock-providers:kind" and mk["imagePullPolicy"] == "Never"
    assert "docker build -t llm-gateway-mock-providers:kind" in script
    assert re.search(r"kind load docker-image .*llm-gateway:kind .*llm-gateway-mock-providers:kind", script)


def test_every_manifest_lives_in_the_smoke_namespace():
    for path in sorted((_KIND / "manifests").glob("*.yaml")):
        for doc in _yaml_all(path):
            if doc["kind"] == "Namespace":
                assert doc["metadata"]["name"] == "llm-gateway-smoke"
            else:
                assert doc["metadata"]["namespace"] == "llm-gateway-smoke", (
                    f"{path.name}: {doc['kind']}/{doc['metadata']['name']}"
                )
    assert 'NS="llm-gateway-smoke"' in _SCRIPT.read_text()
    assert 'NS = "llm-gateway-smoke"' in _E2E_SRC


def test_redis_survives_a_restart_so_the_outage_scenario_tests_recovery_not_reseeding():
    docs = _yaml_all(_KIND / "manifests" / "redis.yaml")
    dep = next(d for d in docs if d["kind"] == "Deployment")
    pod = dep["spec"]["template"]["spec"]
    assert dep["spec"]["strategy"]["type"] == "Recreate"  # RWO volume: never two Redis pods at once
    args = pod["containers"][0]["args"]
    assert "--appendonly" in args and args[args.index("--appendonly") + 1] == "yes"
    assert any(d["kind"] == "PersistentVolumeClaim" for d in docs)
    assert pod["volumes"][0]["persistentVolumeClaim"]["claimName"] == "redis-data"
    svc = next(d for d in docs if d["kind"] == "Service")
    assert svc["metadata"]["name"] == "redis"
    assert _yaml(_KIND / "values-kind.yaml")["redis"]["url"] == "redis://redis:6379/0"


def test_dependencies_are_pinned_off_the_nodes_the_test_drains():
    for name in ("redis.yaml", "mock-providers.yaml", "loadgen.yaml"):
        dep = next(d for d in _yaml_all(_KIND / "manifests" / name) if d["kind"] == "Deployment")
        assert dep["spec"]["template"]["spec"]["nodeSelector"] == {"smoke-role": "infra"}, name
    assert _yaml(_KIND / "values-kind.yaml")["nodeSelector"] == {"smoke-role": "gateway"}


def test_loadgen_uses_a_real_demo_key_and_a_model_that_team_may_call():
    loadgen = _yaml_all(_KIND / "manifests" / "loadgen.yaml")[0]
    env = {e["name"]: e["value"] for e in loadgen["spec"]["template"]["spec"]["containers"][0]["env"]}
    teams = _yaml(_ROOT / "config" / "teams.yaml")["teams"]
    digest = "sha256:" + hashlib.sha256(env["API_KEY"].encode()).hexdigest()
    owner = next((t for t in teams.values() if t["api_key_hash"] == digest), None)
    assert owner is not None, "loadgen API_KEY matches no team in config/teams.yaml"
    assert env["MODEL"] in owner["allowed_models"]
    assert env["TARGET_URL"] == "http://gw/v1/chat/completions"
    assert float(env["RPS"]) == _e2e_const("LOAD_RPS"), "loadgen RPS and the test's LOAD_RPS must agree"
    assert re.search(r'f"/admin/limits/data-science|admin/limits/data-science', _E2E_SRC), (
        "test must raise the same team's caps"
    )
    assert any(t is owner for k, t in teams.items() if k == "data-science"), (
        "the test raises caps for data-science; the key must belong to it"
    )


def test_admin_key_in_the_test_matches_the_values_file():
    values = _yaml(_KIND / "values-kind.yaml")
    m = re.search(r'^ADMIN_KEY = "([^"]+)"', _E2E_SRC, re.M)
    assert m and values["secrets"]["data"]["GATEWAY_ADMIN_KEY"] == m.group(1)


# ------------------------------------------------------------- script


def test_bringup_script_is_valid_bash_and_refuses_non_kind_contexts():
    text = _SCRIPT.read_text()
    assert text.startswith("#!/usr/bin/env bash") and "set -euo pipefail" in text
    assert "refusing non-kind context" in text
    if shutil.which("bash"):
        subprocess.run(["bash", "-n", str(_SCRIPT)], check=True)
    # The workflow invokes it with `bash`, so the file mode (lost by zip/export tools) must not matter.
    assert "bash scripts/kind_smoke_up.sh" in (_ROOT / ".github" / "workflows" / "kind.yml").read_text()


def test_bringup_script_publishes_the_exact_loadgen_file_under_the_configmap_name_the_manifest_mounts():
    text = _SCRIPT.read_text()
    assert (
        "create configmap loadgen-script --from-file=loadgen.py=" in text and "tests/e2e/loadgen.py" in text
    )
    vol = _yaml_all(_KIND / "manifests" / "loadgen.yaml")[0]["spec"]["template"]["spec"]["volumes"][0]
    assert vol["configMap"]["name"] == "loadgen-script"


# ------------------------------------------------------------- the e2e test's own consistency


def test_e2e_test_refuses_to_run_outside_kind_and_requires_explicit_opt_in():
    assert (
        'CONTEXT.startswith("kind-")' in _E2E_SRC and "refusing to run against non-kind context" in _E2E_SRC
    )
    assert 'os.environ.get("KIND_SMOKE") == "1"' in _E2E_SRC
    assert 'REQUIRE_KIND") == "1" and not _ENABLED' in _E2E_SRC


def test_e2e_thresholds_are_consistent_with_the_chart():
    values = _yaml(_CHART / "values.yaml")
    ready = values["probes"]["readiness"]
    flip_floor = ready["periodSeconds"] * ready["failureThreshold"] + ready["timeoutSeconds"]
    assert _e2e_const("READY_FLIP_TIMEOUT") >= flip_floor + 15, (
        "readiness flip deadline leaves no slack over the probe budget"
    )
    # S3 asserts availability never dips below REPLICAS - maxUnavailable.
    assert "REPLICAS - 1" in _E2E_SRC and values["pdb"]["maxUnavailable"] == 1
    assert int(_e2e_const("REPLICAS")) == _yaml(_KIND / "values-kind.yaml")["replicaCount"]
    # S1 asserts availability never dips below REPLICAS: only true with maxUnavailable 0.
    assert re.search(r"maxUnavailable:\s*0", (_CHART / "templates" / "deployment.yaml").read_text())
    # S2's bounds are derived from the chart's drain values, not hand-copied.
    assert '["drain"]' in _E2E_SRC and "GRACE_SECONDS" in _E2E_SRC


# ------------------------------------------------------------- render (needs helm)

_HELM = shutil.which("helm")
if os.environ.get("REQUIRE_HELM") == "1" and not _HELM:
    raise RuntimeError(
        "REQUIRE_HELM=1 but `helm` is not on PATH: values-kind.yaml must be rendered, not skipped"
    )


@pytest.mark.skipif(not _HELM, reason="helm binary not available (REQUIRE_HELM=1 makes this a failure)")
def test_values_kind_renders_the_install_the_scenarios_expect():
    out = subprocess.run(
        [
            _HELM,
            "template",
            "gw",
            str(_CHART),
            "--namespace",
            "llm-gateway-smoke",
            "-f",
            str(_KIND / "values-kind.yaml"),
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    kinds = {d["kind"] for d in docs}
    assert "HorizontalPodAutoscaler" not in kinds and "PodDisruptionBudget" in kinds
    dep = next(d for d in docs if d["kind"] == "Deployment")
    assert dep["metadata"]["name"] == "gw" and dep["spec"]["replicas"] == 3
    spec = dep["spec"]["template"]["spec"]
    assert spec["nodeSelector"] == {"smoke-role": "gateway"}
    assert spec["terminationGracePeriodSeconds"] == int(
        _yaml(_CHART / "values.yaml")["drain"]["timeoutSeconds"]
        + _yaml(_CHART / "values.yaml")["drain"]["preStopSleepSeconds"]
        + _yaml(_CHART / "values.yaml")["drain"]["marginSeconds"]
    )
    assert spec["containers"][0]["image"] == "llm-gateway:kind"
    cm = next(d for d in docs if d["kind"] == "ConfigMap")
    assert cm["data"]["OPENAI_BASE_URL"] == "http://mock-providers:9000/openai"
    assert cm["data"]["REDIS_URL"] == "redis://redis:6379/0"
    svc = next(d for d in docs if d["kind"] == "Service")
    assert svc["metadata"]["name"] == "gw" and svc["spec"]["ports"][0]["port"] == 80


# ------------------------------------------------------------- helm.yml integration


def test_helm_workflow_runs_this_module_so_the_render_test_cannot_skip_in_ci():
    wf = yaml.safe_load((_ROOT / ".github" / "workflows" / "helm.yml").read_text())
    runs = "\n".join(s.get("run", "") for s in wf["jobs"]["helm-chart"]["steps"])
    assert "tests/unit/test_kind_smoke_assets.py" in runs
    triggers = wf.get("on") or wf.get(True)
    for event in ("push", "pull_request"):
        assert "deploy/kind/**" in triggers[event]["paths"]
        assert "tests/unit/test_kind_smoke_assets.py" in triggers[event]["paths"]
