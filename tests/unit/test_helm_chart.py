"""
test_helm_chart.py

Phase 10c: guards for deploy/helm/llm-gateway.

Two layers:

STATIC (always run, no helm needed): chart metadata, values vs. the JSON
schema, template block balance, and the cross-file invariants that a casual
edit would silently break -- the chart's drain defaults must equal the
Dockerfile's and the app's, every env var the chart sets must be one the app
actually reads, the ServiceMonitor job label must match what alerts.yml
selects on.

RENDERED (need the `helm` binary): `helm template` every CI values file and
assert on the real manifests -- rolling update, derived
terminationGracePeriodSeconds, probe paths, computed-config-wins, PDB only
with 2+ replicas, and that bad values FAIL to render. These skip when helm is
absent, and FAIL (not skip) when REQUIRE_HELM=1, which the `helm.yml`
workflow sets, so a green CI run means the chart was actually rendered.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from app.core.config import GatewaySettings

_ROOT = Path(__file__).resolve().parents[2]
_CHART = _ROOT / "deploy" / "helm" / "llm-gateway"
_CI_VALUES = sorted((_CHART / "ci").glob("values-*.yaml"))
_DOCKERFILE = (_ROOT / "Dockerfile").read_text()

HELM = shutil.which("helm")


def _merge(base: dict, over: dict) -> dict:
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = value
    return base


def _values(*files: Path) -> dict:
    values = yaml.safe_load((_CHART / "values.yaml").read_text())
    for f in files:
        _merge(values, yaml.safe_load(f.read_text()) or {})
    return values


def _dockerfile_env(name: str) -> float:
    match = re.search(rf"\b{name}=(\d+(?:\.\d+)?)", _DOCKERFILE)
    assert match, f"Dockerfile must set {name}"
    return float(match.group(1))


# ============================ STATIC ============================


def test_chart_metadata():
    chart = yaml.safe_load((_CHART / "Chart.yaml").read_text())
    assert chart["apiVersion"] == "v2" and chart["name"] == "llm-gateway"
    assert chart["type"] == "application"
    assert re.fullmatch(r"\d+\.\d+\.\d+", chart["version"])


def test_ci_values_files_exist_for_the_shapes_we_support():
    names = {p.name for p in _CI_VALUES}
    assert {"values-default.yaml", "values-minimal.yaml", "values-sentinel.yaml", "values-full.yaml"} <= names


@pytest.mark.parametrize("overlay", [None, *_CI_VALUES], ids=lambda p: "values.yaml" if p is None else p.name)
def test_values_validate_against_the_schema(overlay):
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((_CHART / "values.schema.json").read_text())
    jsonschema.Draft7Validator.check_schema(schema)
    jsonschema.validate(_values(*([overlay] if overlay else [])), schema)


def test_schema_rejects_the_values_that_would_break_shutdown_or_ha():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((_CHART / "values.schema.json").read_text())

    bad_margin = _values()
    bad_margin["drain"]["marginSeconds"] = 4  # grace could not cover uvicorn's backstop
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(bad_margin, schema)

    no_sentinels = _values()
    no_sentinels["redis"].update(mode="sentinel", sentinels=[])
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(no_sentinels, schema)

    malformed = _values()
    malformed["redis"].update(mode="sentinel", sentinels=["no-port"])
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(malformed, schema)

    unknown_mode = _values()
    unknown_mode["redis"]["mode"] = "cluster"
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(unknown_mode, schema)


@pytest.mark.parametrize("template", sorted((_CHART / "templates").glob("*")), ids=lambda p: p.name)
def test_template_blocks_are_balanced(template):
    """Cheap guard for the commonest blind-authoring error: an unclosed
    {{ if }} / {{ range }} / {{ with }} / {{ define }}."""
    text = template.read_text()
    assert text.count("{{") == text.count("}}"), "unbalanced action delimiters"
    # Drop template comments, then count block openers vs `end`.
    text = re.sub(r"\{\{-?\s*/\*.*?\*/\s*-?\}\}", "", text, flags=re.S)
    opens = len(re.findall(r"\{\{-?\s*(?:if|range|with|define|block)\b", text))
    ends = len(re.findall(r"\{\{-?\s*end\b", text))
    assert opens == ends, f"{opens} block openers vs {ends} `end`s"


def test_chart_drain_defaults_match_the_dockerfile_and_the_app():
    drain = _values()["drain"]
    settings = GatewaySettings()
    assert (
        drain["timeoutSeconds"] == _dockerfile_env("DRAIN_TIMEOUT_SECONDS") == settings.drain_timeout_seconds
    )
    assert drain["backgroundTimeoutSeconds"] == settings.drain_background_timeout_seconds
    redis = _values()["redis"]
    assert redis["topologyPollSeconds"] == settings.redis_topology_poll_seconds
    assert redis["configStaleIfErrorSeconds"] == settings.config_stale_if_error_seconds
    assert redis["masterName"] == settings.redis_sentinel_master_name


def test_default_termination_grace_is_the_documented_sixty_seconds():
    drain = _values()["drain"]
    assert drain["timeoutSeconds"] + drain["preStopSleepSeconds"] + drain["marginSeconds"] == 60
    # ...and covers preStop + uvicorn's backstop (drain + 5).
    assert drain["preStopSleepSeconds"] + drain["timeoutSeconds"] + 5 <= 60


def test_every_env_var_the_chart_sets_is_one_the_app_reads():
    """A typo'd key in the ConfigMap is silently ignored by the app. Names in
    configmap.yaml (quoted, upper-case) must all be read by app code or be a
    Dockerfile-only variable."""
    configmap = (_CHART / "templates" / "configmap.yaml").read_text()
    chart_names = set(re.findall(r'"([A-Z][A-Z0-9_]{3,})"', configmap))
    assert len(chart_names) >= 12, "regex found too few names; the template changed shape"

    app_text = "\n".join(p.read_text() for p in (_ROOT / "app").rglob("*.py"))
    app_names = set(re.findall(r'environ(?:\.get)?\(\s*"([A-Z][A-Z0-9_]+)"', app_text)) | set(
        re.findall(r'environ\["([A-Z][A-Z0-9_]+)"\]', app_text)
    )
    dockerfile_names = set(re.findall(r"\b([A-Z][A-Z0-9_]+)=\d", _DOCKERFILE))
    unknown = chart_names - app_names - dockerfile_names
    assert not unknown, f"chart sets env vars nothing reads: {sorted(unknown)}"


def test_servicemonitor_job_label_is_what_the_alerts_select_on():
    chart_name = (_CHART / "templates" / "_helpers.tpl").read_text()
    assert re.search(r'define "llm-gateway.name" -}}\s*llm-gateway\s*\{\{-\s*end', chart_name), (
        'the constant app name is the Prometheus job; alerts.yml selects job="llm-gateway"'
    )
    sm = (_CHART / "templates" / "servicemonitor.yaml").read_text()
    assert "jobLabel: app.kubernetes.io/name" in sm
    alerts = (_ROOT / "deploy" / "prometheus" / "alerts.yml").read_text()
    assert 'job="llm-gateway"' in alerts


def test_deployment_template_carries_the_non_negotiable_settings():
    text = (_CHART / "templates" / "deployment.yaml").read_text()
    assert "maxUnavailable: 0" in text
    for path in ("/startupz", "/readyz", "/livez"):
        assert path in text
    assert "preStop" in text and "terminationGracePeriodSeconds" in text
    assert "readOnlyRootFilesystem: true" in text and "runAsNonRoot: true" in text
    # Liveness must be the process-only endpoint: never /readyz (a Redis outage must not restart every pod).
    live = text.split("livenessProbe:")[1].split("lifecycle:")[0]
    assert "/livez" in live and "/readyz" not in live


# ============================ RENDERED (needs helm) ============================

_REQUIRE = __import__("os").environ.get("REQUIRE_HELM") == "1"
if _REQUIRE and not HELM:
    raise RuntimeError("REQUIRE_HELM=1 but `helm` is not on PATH: the chart must be rendered, not skipped")

needs_helm = pytest.mark.skipif(
    not HELM, reason="helm binary not available (REQUIRE_HELM=1 makes this a failure)"
)


def _render(*values_files: Path, sets: dict | None = None, release: str = "gw") -> list[dict]:
    cmd = [HELM, "template", release, str(_CHART)]
    for f in values_files:
        cmd += ["-f", str(f)]
    for key, value in (sets or {}).items():
        cmd += ["--set", f"{key}={value}"]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    assert out.returncode == 0, f"helm template failed:\n{out.stderr}"
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def _render_fails(*values_files: Path, sets: dict | None = None) -> str:
    cmd = [HELM, "template", "gw", str(_CHART)]
    for f in values_files:
        cmd += ["-f", str(f)]
    for key, value in (sets or {}).items():
        cmd += ["--set", f"{key}={value}"]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    assert out.returncode != 0, "expected helm template to fail"
    return out.stderr


def _by_kind(docs: list[dict], kind: str) -> list[dict]:
    return [d for d in docs if d["kind"] == kind]


def _one(docs: list[dict], kind: str) -> dict:
    found = _by_kind(docs, kind)
    assert len(found) == 1, f"expected exactly one {kind}, got {len(found)}"
    return found[0]


def _file(name: str) -> Path:
    return _CHART / "ci" / name


@needs_helm
def test_default_render_is_a_safe_rolling_deployment():
    docs = _render(_file("values-default.yaml"))
    dep = _one(docs, "Deployment")
    spec = dep["spec"]
    assert "replicas" not in spec, "with an HPA the Deployment must not pin replicas"
    assert spec["strategy"]["rollingUpdate"] == {"maxUnavailable": 0, "maxSurge": 1}
    pod = spec["template"]["spec"]
    assert pod["terminationGracePeriodSeconds"] == 60
    c = pod["containers"][0]
    assert c["startupProbe"]["httpGet"]["path"] == "/startupz"
    assert c["readinessProbe"]["httpGet"]["path"] == "/readyz"
    assert c["livenessProbe"]["httpGet"]["path"] == "/livez"
    assert c["lifecycle"]["preStop"]["exec"]["command"][-1] == "sleep 5"
    assert c["securityContext"]["readOnlyRootFilesystem"] is True
    assert pod["automountServiceAccountToken"] is False
    assert {_k["kind"] for _k in docs} >= {
        "ConfigMap", "Deployment", "HorizontalPodAutoscaler", "NetworkPolicy",
        "PodDisruptionBudget", "Service", "ServiceAccount",
    }  # fmt: skip
    cm = _one(docs, "ConfigMap")["data"]
    assert cm["DRAIN_TIMEOUT_SECONDS"] == "45" and cm["UVICORN_GRACEFUL_SHUTDOWN_SECONDS"] == "50"
    assert cm["REDIS_MODE"] == "standalone" and "REDIS_URL" in cm and "REDIS_SENTINELS" not in cm
    assert not _by_kind(docs, "Secret"), "no Secret unless secrets.create"
    assert not _by_kind(docs, "ServiceMonitor")


@needs_helm
def test_minimal_render_has_no_pdb_hpa_or_networkpolicy():
    docs = _render(_file("values-minimal.yaml"))
    assert _one(docs, "Deployment")["spec"]["replicas"] == 1
    for kind in ("PodDisruptionBudget", "HorizontalPodAutoscaler", "NetworkPolicy"):
        assert not _by_kind(docs, kind), f"{kind} must not render for a single replica / disabled"
    assert "topologySpreadConstraints" not in _one(docs, "Deployment")["spec"]["template"]["spec"]


@needs_helm
def test_sentinel_render_wires_redis_and_computed_values_win():
    docs = _render(_file("values-sentinel.yaml"))
    cm = _one(docs, "ConfigMap")["data"]
    assert cm["REDIS_MODE"] == "sentinel"
    assert (
        cm["REDIS_SENTINELS"]
        == "sentinel-0.redis.svc:26379,sentinel-1.redis.svc:26379,sentinel-2.redis.svc:26379"
    )
    assert cm["REDIS_SENTINEL_MASTER_NAME"] == "mymaster" and "REDIS_URL" not in cm
    assert cm["REDIS_RETRY_ATTEMPTS"] == "2"
    assert cm["OTEL_EXPORTER_OTLP_ENDPOINT"].startswith("http://otel-collector")  # `config` passes through
    # values-sentinel repeats DRAIN_TIMEOUT_SECONDS: "1" under `config`; the computed 60 must win.
    assert cm["DRAIN_TIMEOUT_SECONDS"] == "60" and cm["UVICORN_GRACEFUL_SHUTDOWN_SECONDS"] == "65"
    dep = _one(docs, "Deployment")
    assert dep["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] == 75
    env_from = dep["spec"]["template"]["spec"]["containers"][0]["envFrom"]
    assert {"secretRef": {"name": "llm-gateway-secrets"}} in env_from


@needs_helm
def test_full_render_includes_every_optional_resource():
    docs = _render(_file("values-full.yaml"))
    assert _one(docs, "Deployment")["metadata"]["name"] == "gw"  # fullnameOverride
    sm = _one(docs, "ServiceMonitor")
    assert sm["spec"]["jobLabel"] == "app.kubernetes.io/name"
    assert sm["metadata"]["labels"]["app.kubernetes.io/name"] == "llm-gateway"  # -> job="llm-gateway"
    assert sm["metadata"]["labels"]["release"] == "prometheus"
    assert _one(docs, "Secret")["stringData"]["GATEWAY_ADMIN_KEY"] == "dev-only"
    np = _one(docs, "NetworkPolicy")["spec"]
    assert any(
        r["ports"][0]["port"] == 4318
        for r in np["egress"]
        if r["ports"][0]["port"] not in (53, 443, 6379, 26379)
    )
    pod = _one(docs, "Deployment")["spec"]["template"]
    assert pod["metadata"]["labels"]["team"] == "platform"
    assert pod["metadata"]["annotations"]["example.com/annotation"] == "1"
    assert {"name": "EXTRA", "value": "1"} in pod["spec"]["containers"][0]["env"]


@needs_helm
@pytest.mark.parametrize("overlay", _CI_VALUES, ids=lambda p: p.name)
def test_shutdown_budget_invariants_hold_in_every_rendering(overlay):
    docs = _render(overlay)
    dep = _one(docs, "Deployment")["spec"]["template"]["spec"]
    grace = dep["terminationGracePeriodSeconds"]
    cm = _one(docs, "ConfigMap")["data"]
    drain, uvicorn = int(cm["DRAIN_TIMEOUT_SECONDS"]), int(cm["UVICORN_GRACEFUL_SHUTDOWN_SECONDS"])
    pre_stop = int(dep["containers"][0]["lifecycle"]["preStop"]["exec"]["command"][-1].split()[-1])
    assert uvicorn >= drain + 5, "uvicorn's backstop must outlast the app drain"
    assert grace >= pre_stop + uvicorn, "the pod must not be SIGKILLed before uvicorn's backstop"


@needs_helm
def test_pdb_and_hpa_agree_with_the_replica_floor():
    docs = _render(_file("values-default.yaml"))
    hpa = _one(docs, "HorizontalPodAutoscaler")["spec"]
    pdb = _one(docs, "PodDisruptionBudget")["spec"]
    assert hpa["minReplicas"] >= 2 and pdb["maxUnavailable"] == 1
    assert hpa["scaleTargetRef"]["name"] == _one(docs, "Deployment")["metadata"]["name"]


@needs_helm
def test_rendering_refuses_unsafe_or_incomplete_values():
    assert "image.repository is required" in _render_fails()
    assert "redis.sentinels" in _render_fails(_file("values-default.yaml"), sets={"redis.mode": "sentinel"})
    # Schema floor on the margin (also enforced in the template).
    _render_fails(_file("values-default.yaml"), sets={"drain.marginSeconds": 4})
    _render_fails(_file("values-default.yaml"), sets={"redis.mode": "cluster"})


@needs_helm
def test_the_rendered_config_keys_are_all_known_to_the_app():
    docs = _render(_file("values-sentinel.yaml"))
    cm_keys = set(_one(docs, "ConfigMap")["data"])
    app_text = "\n".join(p.read_text() for p in (_ROOT / "app").rglob("*.py"))
    known = set(re.findall(r'environ(?:\.get)?\(\s*"([A-Z][A-Z0-9_]+)"', app_text)) | set(
        re.findall(r"\b([A-Z][A-Z0-9_]+)=\d", _DOCKERFILE)
    )
    assert cm_keys <= known, f"unknown keys in the rendered ConfigMap: {sorted(cm_keys - known)}"


# ============================ CI WORKFLOW GUARD ============================


def test_helm_workflow_cannot_go_green_without_rendering():
    wf = yaml.safe_load((_ROOT / ".github" / "workflows" / "helm.yml").read_text())
    triggers = wf.get("on") or wf.get(True)
    assert "pull_request" in triggers and "push" in triggers
    job = wf["jobs"]["helm-chart"]
    assert job["env"]["REQUIRE_HELM"] == "1"
    steps = list(job["steps"])
    runs = "\n".join(s.get("run", "") for s in steps)
    uses = [s.get("uses", "") for s in steps]
    assert any(u.startswith("azure/setup-helm@") for u in uses), "helm must be installed, not assumed"
    assert "helm lint" in runs and "--strict" in runs
    assert "tests/unit/test_helm_chart.py" in runs
    assert "kubeconform" in runs and "-strict" in runs
    # kubeconform is pinned by tag (no `latest`).
    assert re.search(r"kubeconform:v\d+\.\d+\.\d+", runs), "pin the kubeconform image"
    # every ci values file is linted/validated by a loop over the directory, not a hand-kept list.
    assert "/ci/values-*.yaml" in runs and "deploy/helm/llm-gateway" in runs
