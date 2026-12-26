"""
test_quality_rules.py

Phase 11c-1: deploy/prometheus/quality.yml (+ quality_baselines.yml, + the promtool
unit tests in deploy/prometheus/tests/quality_test.yml).

IMPORTANT LIMIT: this is not promtool and it is not a Prometheus. It validates
structure, that every metric/label/bucket the rules rely on is really emitted by the
code, that every expression parses as PromQL (when promql-parser is installed; this is
SYNTAX only), and the Wilson arithmetic by evaluating the expression parsed OUT OF THE
YAML in Python against an independent reference. Vector-matching semantics (group_left,
`and on (...)`) are only ever checked by `promtool test rules`, which runs in
.github/workflows/prometheus-rules.yml.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

import pytest
import yaml

from app.core.config import GatewaySettings
from app.observability.metrics import build_metrics

_ROOT = Path(__file__).resolve().parents[2]
_PROM = _ROOT / "deploy" / "prometheus"
QUALITY = yaml.safe_load((_PROM / "quality.yml").read_text())
BASELINES = yaml.safe_load((_PROM / "quality_baselines.yml").read_text())
PROMTOOL_TESTS = yaml.safe_load((_PROM / "tests" / "quality_test.yml").read_text())
ALL_GROUPS = QUALITY["groups"] + BASELINES["groups"]
ALL_RULES = [r for g in ALL_GROUPS for r in g["rules"]]
ALERTS = [r for r in ALL_RULES if "alert" in r]
RECORDS = [r for r in ALL_RULES if "record" in r]


def _group(name: str) -> dict:
    return next(g for g in QUALITY["groups"] if g["name"] == name)


def _expr(record: str, *, contains: str = "", **labels) -> str:
    return next(
        r["expr"]
        for r in RECORDS
        if r["record"] == record
        and contains in r["expr"]
        and all(r.get("labels", {}).get(k) == v for k, v in labels.items())
    )


# -- structure ----------------------------------------------------------------


def test_every_alert_is_a_warning_in_the_quality_area_with_actionable_text():
    assert {a["alert"] for a in ALERTS} == {
        "QualityHeuristicBadRateHigh",
        "QualityJudgeBadRateHigh",
        "QualityFallbackGap",
        "SemanticCacheQualityGap",
        "EvalScoringStalled",
        "EvalDropRateHigh",
        "EvalJudgeUnavailable",
        "EvalQueueSaturated",
        "JudgeUncalibrated",
        "ShadowDropRateHigh",
        "ShadowCandidateFailing",
        "CanaryRolledBack",
        "CanaryGuardBlind",
    }
    for a in ALERTS:
        assert a["labels"] == {"severity": "warning", "area": "quality"}, a["alert"]
        assert "for" in a and a["annotations"]["summary"] and len(a["annotations"]["description"]) > 80


def test_judge_alerts_point_at_the_calibration_gauge_and_name_real_settings():
    for name in ("QualityJudgeBadRateHigh", "SemanticCacheQualityGap"):
        desc = next(a for a in ALERTS if a["alert"] == name)["annotations"]["description"]
        assert "gen_ai_eval_judge_calibrated" in desc, name
    cache = next(a for a in ALERTS if a["alert"] == "SemanticCacheQualityGap")["annotations"]["description"]
    assert "CACHE_SIMILARITY_THRESHOLD" in cache and "SEMANTIC_CACHE_THRESHOLD" not in cache


def test_every_env_var_and_command_named_in_alert_text_exists():
    import app.core.config as cfg

    src = Path(cfg.__file__).read_text()
    for a in ALERTS:
        text = a["annotations"]["description"]
        for var in re.findall(r"\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b", text):
            assert f'"{var}"' in src, f"{a['alert']} names {var}, which the gateway does not read"


def test_every_group_uses_a_60s_interval_matching_the_promtool_tests():
    assert all(g["interval"] == "60s" for g in ALL_GROUPS)
    assert PROMTOOL_TESTS["evaluation_interval"] == "1m"


def test_promtool_test_file_points_at_real_rule_files_and_covers_every_core_alert():
    for rf in PROMTOOL_TESTS["rule_files"]:
        assert (_PROM / "tests" / rf).resolve().exists(), rf
    tested = {t["alertname"] for case in PROMTOOL_TESTS["tests"] for t in case.get("alert_rule_test", [])}
    assert {
        "QualityHeuristicBadRateHigh",
        "QualityJudgeBadRateHigh",
        "QualityFallbackGap",
        "EvalScoringStalled",
        "EvalQueueSaturated",
        "JudgeUncalibrated",
        "ShadowDropRateHigh",
        "ShadowCandidateFailing",
        "CanaryRolledBack",
        "CanaryGuardBlind",
    } <= tested


def test_prometheus_loads_the_new_rule_files_and_compose_mounts_them():
    prom = yaml.safe_load((_ROOT / "deploy/prometheus/prometheus.yml").read_text())
    assert {"quality.yml", "quality_baselines.yml"} <= set(prom["rule_files"])
    compose = (_ROOT / "docker-compose.yml").read_text()
    for f in ("quality.yml", "quality_baselines.yml"):
        assert f"./deploy/prometheus/{f}:/etc/prometheus/{f}:ro" in compose


# -- thresholds (decisions F3/F5) ---------------------------------------------


def test_heuristic_thresholds_are_the_signed_off_values_one_per_binary_scorer():
    thr = {
        r["labels"]["scorer"]: float(re.search(r"vector\(([\d.]+)\)", r["expr"]).group(1))
        for r in RECORDS
        if r["record"] == "gateway:quality_bad_threshold"
    }
    assert thr == {"format": 0.05, "truncation": 0.10, "json_validity": 0.05, "refusal": 0.15}


def test_no_baseline_is_active_for_a_real_route_by_default():
    rows = [r for r in RECORDS if r["record"] == "gateway:quality_judge_bad_baseline"]
    assert rows and all(r["labels"]["route"].startswith("example:") for r in rows)


def test_queue_alert_threshold_is_80_percent_of_the_default_queue_capacity():
    expr = next(a for a in ALERTS if a["alert"] == "EvalQueueSaturated")["expr"]
    assert int(re.search(r">=\s*(\d+)", expr).group(1)) == int(GatewaySettings().eval_queue_max * 0.8)


# -- the rules only reference things the code really emits --------------------


def _declared() -> tuple[set[str], dict]:
    m = build_metrics()
    names = set()
    for fam in m.registry.collect():
        names.add(fam.name)
    return names, m


def test_every_referenced_gen_ai_metric_is_declared():
    declared, _ = _declared()
    referenced = set()
    for r in ALL_RULES:
        referenced.update(re.findall(r"\bgen_ai_[a-z_]+\b", r["expr"]))
    assert referenced
    normalised = {re.sub(r"(_bucket|_sum|_count|_total)$", "", n) for n in referenced}
    declared_norm = {re.sub(r"(_total)$", "", n) for n in declared}
    assert normalised <= declared_norm, normalised - declared_norm


def test_bad_buckets_exist_on_the_histogram_and_labels_match_the_code():
    _, m = _declared()
    m.eval_score.labels(route="r", model="m", provider="p", scorer="s", sampled_for="base").observe(0)
    samples = [s for f in m.registry.collect() if f.name == "gen_ai_eval_score" for s in f.samples]
    les = {s.labels["le"] for s in samples if s.name.endswith("_bucket")}
    assert {"0.0", "0.25"} <= les, les  # the two literals quality.yml selects on
    assert {"route", "model", "provider", "scorer", "sampled_for"} <= set(samples[0].labels)


def test_every_dropped_reason_the_alerts_exclude_or_select_is_a_real_reason():
    src = (_ROOT / "app/quality/service.py").read_text()
    reasons = set(re.findall(r'_drop\("([a-z_]+)"\)', src))
    assert {"rate_cap", "queue_full"} <= reasons
    assert any("judge_" in m for m in re.findall(r'_drop\(f"([a-z_{}.]+)"\)', src))
    for name in ("EvalDropRateHigh", "EvalJudgeUnavailable"):
        expr = next(a for a in ALERTS if a["alert"] == name)["expr"]
        for lit in re.findall(r'reason!?~"([^"]+)"', expr):
            assert lit in {"rate_cap|judge_.*", "judge_.*"}


def test_every_scorer_name_in_the_rules_exists():
    from app.quality import scorers

    names = {
        c.name
        for c in vars(scorers).values()
        if isinstance(c, type) and isinstance(getattr(c, "name", None), str)
    }
    binary = set(re.search(r'scorer=~"([^"]+)"', _expr("gateway:quality_eval_bad:1h")).group(1).split("|"))
    assert binary <= names, binary - names


# -- syntax: every expression parses (when the optional parser is installed) ---


def test_every_expression_parses_as_promql():
    pp = pytest.importorskip("promql_parser")
    for r in ALL_RULES:
        pp.parse(r["expr"])


# -- arithmetic: the Wilson rule against an independent reference -------------


def wilson_lo(k: float, n: float, z: float = 1.96) -> float:
    p = k / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max((centre - margin) / (1 + z * z / n), 0.0)


def _eval_wilson(window: str, k: float, n: float) -> float | None:
    expr = " ".join(_expr(f"gateway:quality_bad_wilson_lower:{window}").split())
    arith, _, gate = expr.partition(" and ")
    assert gate == f"gateway:quality_eval_n:{window} >= 30"
    if n < 30:  # the gate removes the series
        return None
    py = (
        arith.replace(f"gateway:quality_bad_ratio:{window}", "P")
        .replace(f"gateway:quality_eval_n:{window}", "N")
        .replace("^", "**")
        .replace("clamp_min", "max_")
        .replace("sqrt", "sqrt_")
    )
    assert re.fullmatch(r"[PN\d\s.+\-*/(),a-z_]+", py), py  # nothing but arithmetic reaches eval
    env = {"max_": max, "sqrt_": math.sqrt, "__builtins__": {}}
    return eval(py, env, {"P": min(k / n, 1.0), "N": n})


@pytest.mark.parametrize("window", ["1h", "6h"])
@pytest.mark.parametrize(
    ("k", "n"), [(0, 30), (1, 30), (3, 30), (15, 30), (30, 30), (6, 120), (120, 600), (0, 5000), (60, 1200)]
)
def test_wilson_rule_matches_reference_implementation(window, k, n):
    assert _eval_wilson(window, k, n) == pytest.approx(wilson_lo(k, n), abs=1e-4)


@pytest.mark.parametrize("window", ["1h", "6h"])
def test_below_the_sample_floor_the_rule_yields_nothing(window):
    assert _eval_wilson(window, 29, 29) is None


def test_lower_bound_is_far_less_noisy_than_the_raw_rate_on_a_healthy_system():
    """The reason for F2: at a 5% threshold and n=30 a raw rate false-alarms often; the bound does not."""
    from math import comb

    n, thr, true_p = 30, 0.05, 0.02
    pmf = [comb(n, k) * true_p**k * (1 - true_p) ** (n - k) for k in range(n + 1)]
    raw = sum(pmf[k] for k in range(n + 1) if k / n > thr)
    wil = sum(pmf[k] for k in range(n + 1) if wilson_lo(k, n) > thr)
    assert raw > 0.10 and wil < 0.02, (raw, wil)


def test_gap_rule_is_a_two_proportion_lower_bound_with_a_floor_on_both_populations():
    expr = " ".join(
        _expr(
            "gateway:quality_gap_lower:1h",
            population="fallback",
        ).split()
    )
    assert "1.96 * sqrt" in expr and expr.count(">= 30") == 2
    assert 'sampled_for="fallback"' in expr and 'sampled_for="base"' in expr and "window" not in expr


def test_quality_dashboard_only_uses_recorded_series_that_quality_yml_defines():
    import json

    doc = json.loads((_ROOT / "deploy/grafana/dashboards/quality.json").read_text())
    recorded = {r["record"] for r in RECORDS}
    used = set()
    for panel in doc["panels"]:
        for t in panel["targets"]:
            used.update(re.findall(r"\bgateway:[a-z_]+:\w+|\bgateway:[a-z_]+", t["expr"]))
    assert used and used <= recorded, used - recorded
    ids = [p["id"] for p in doc["panels"]]
    assert len(ids) == len(set(ids))


def test_promtool_workflow_runs_check_and_test_on_the_same_image_compose_uses():
    wf = yaml.safe_load((_ROOT / ".github/workflows/prometheus-rules.yml").read_text())
    image = wf["env"]["PROMETHEUS_IMAGE"]
    compose = yaml.safe_load((_ROOT / "docker-compose.yml").read_text())
    assert compose["services"]["prometheus"]["image"] == image
    runs = " ".join(s.get("run", "") for s in wf["jobs"]["promtool"]["steps"])
    for needle in (
        "check config",
        "check rules",
        "test rules",
        "quality.yml",
        "quality_baselines.yml",
        "tests/quality_test.yml",
    ):
        assert needle in runs, needle
    # every rule file the workflow checks must exist
    for f in re.findall(r"/p/([\w/]+\.yml)", runs):
        assert (_PROM / f).exists(), f


@pytest.mark.parametrize("window", ["1h", "6h"])
def test_bad_means_zero_for_binary_scorers_and_at_most_a_quarter_for_the_judge(window):
    expr = " ".join(_expr(f"gateway:quality_eval_bad:{window}").split())
    binary, judge = expr.split(" or ")
    assert 'le="0.0"' in binary and 'le="0.25"' not in binary and 'scorer=~"' in binary
    assert 'le="0.25"' in judge and 'scorer="judge"' in judge and 'le="0.0"' not in judge


def test_judge_uncalibrated_alert_fires_on_zero_and_only_while_the_judge_is_scoring():
    expr = " ".join(next(a for a in ALERTS if a["alert"] == "JudgeUncalibrated")["expr"].split())
    assert "max(gen_ai_eval_judge_calibrated) == 0" in expr
    assert 'gateway:quality_eval_n:1h{scorer="judge"}' in expr and "> 0" in expr


def test_shadow_drop_alert_excludes_the_configured_cap_and_candidate_failures():
    drop = " ".join(next(a for a in ALERTS if a["alert"] == "ShadowDropRateHigh")["expr"].split())
    assert drop.count('reason!~"rate_cap|candidate_.*"') == 3, "numerator, denominator and volume floor"
    cand = " ".join(next(a for a in ALERTS if a["alert"] == "ShadowCandidateFailing")["expr"].split())
    assert 'reason=~"candidate_.*"' in cand and "rate_cap" not in cand
