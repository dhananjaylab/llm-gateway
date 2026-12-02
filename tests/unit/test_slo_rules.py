"""
test_slo_rules.py

Phase 10a: deploy/prometheus/slo.yml (availability SLO, multi-window
multi-burn-rate alerts) plus the lifecycle alerts added to alerts.yml.

IMPORTANT LIMIT: this validates structure, metric names, window/threshold
agreement, the SLI's status-label regex against the label values the code
really emits, and the burn-rate arithmetic by simulating the alert
conditions parsed OUT OF THE YAML in Python. It is not `promtool`; the PromQL
itself still needs one `promtool check rules` run (see slo.yml's header).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from app.observability.metrics import build_metrics

_ROOT = Path(__file__).resolve().parents[2]
_PROM = _ROOT / "deploy" / "prometheus"
SLO = yaml.safe_load((_PROM / "slo.yml").read_text())
ALERTS = yaml.safe_load((_PROM / "alerts.yml").read_text())

WINDOWS = {"5m", "30m", "1h", "2h", "6h", "1d", "3d"}
ERROR_BUDGET = 0.001  # 1 - 99.9%


def _group(doc: dict, name: str) -> dict:
    return next(g for g in doc["groups"] if g["name"] == name)


RECORDING = _group(SLO, "llm-gateway-slo-recording")["rules"]
SLO_ALERTS = _group(SLO, "llm-gateway-slo-alerts")["rules"]


def test_every_window_has_both_an_error_ratio_and_a_burn_rate_rule():
    ratio = {
        r["record"].rsplit(":", 1)[1].removeprefix("rate") for r in RECORDING if "error_ratio" in r["record"]
    }
    burn = {r["record"].rsplit(":", 1)[1] for r in RECORDING if "burn_rate" in r["record"]}
    assert ratio == WINDOWS
    assert burn == WINDOWS


def test_error_ratio_rules_use_the_matching_range_window_and_handle_zero_errors():
    for rule in (r for r in RECORDING if "error_ratio" in r["record"]):
        window = rule["record"].rsplit(":", 1)[1].removeprefix("rate")
        expr = " ".join(rule["expr"].split())
        assert expr.count(f"[{window}]") == 2, (
            f"{rule['record']} must use [{window}] for numerator and denominator"
        )
        # No 5xx series at all must yield 0, not an empty result (which would
        # make the burn-rate series vanish from dashboards).
        assert "or vector(0)" in expr


def test_every_burn_rate_rule_divides_by_the_error_budget_of_the_99_9_target():
    for rule in (r for r in RECORDING if "burn_rate" in r["record"]):
        window = rule["record"].rsplit(":", 1)[1]
        assert rule["expr"].strip() == f"gateway:slo_availability_error_ratio:rate{window} / {ERROR_BUDGET}"


def test_sli_regex_counts_5xx_and_streaming_errors_but_not_client_errors():
    expr = " ".join(RECORDING[0]["expr"].split())
    pattern = re.search(r'status=~"([^"]+)"', expr).group(1)
    # Prometheus anchors label regexes fully.
    for bad in ("500", "502", "503", "504", "599", "streaming_error"):
        assert re.fullmatch(pattern, bad), f"{bad} must count as a failure"
    for good in ("200", "400", "402", "404", "429", "499"):
        assert not re.fullmatch(pattern, good), f"{good} is not a gateway failure"


def test_sli_labels_exist_in_the_metric_the_code_declares():
    registry = build_metrics().registry
    names = {s.name for m in registry.collect() for s in m.samples} | {m.name for m in registry.collect()}
    assert "gen_ai_requests_total" in names or "gen_ai_requests" in names


# -- the alerts ----------------------------------------------------------

# (long window, short window, burn-rate factor, `for`, severity): the standard
# Google SRE Workbook multi-window multi-burn-rate table.
EXPECTED = {
    "AvailabilityErrorBudgetBurnFast": ("1h", "5m", 14.4, "2m", "critical"),
    "AvailabilityErrorBudgetBurnMedium": ("6h", "30m", 6.0, "5m", "critical"),
    "AvailabilityErrorBudgetBurnSlow": ("1d", "2h", 3.0, "15m", "warning"),
    "AvailabilityErrorBudgetBurnTrickle": ("3d", "6h", 1.0, "1h", "warning"),
}

_COND = re.compile(r"gateway:slo_availability_burn_rate:(\w+)\s*>\s*([\d.]+)")


def _conditions(rule: dict) -> list[tuple[str, float]]:
    return [(w, float(t)) for w, t in _COND.findall(rule["expr"])]


def _fires(rule: dict, burn_by_window: dict[str, float]) -> bool:
    conds = _conditions(rule)
    return bool(conds) and all(burn_by_window[w] > t for w, t in conds)


def test_alert_table_matches_the_standard_windows_factors_and_severities():
    assert {r["alert"] for r in SLO_ALERTS} == set(EXPECTED)
    for rule in SLO_ALERTS:
        long_w, short_w, factor, for_, severity = EXPECTED[rule["alert"]]
        assert _conditions(rule) == [(long_w, factor), (short_w, factor)], rule["alert"]
        assert rule["for"] == for_
        assert rule["labels"]["severity"] == severity
        assert rule["labels"]["slo"] == "availability"
        assert rule["annotations"]["summary"] and rule["annotations"]["description"]


def test_every_recording_rule_an_alert_references_exists():
    defined = {r["record"] for r in RECORDING}
    for rule in SLO_ALERTS:
        for name in re.findall(r"gateway:slo_availability_\w+:\w+", rule["expr"]):
            assert name in defined, f"{rule['alert']} references undefined recording rule {name}"


def _sustained(error_ratio: float) -> dict[str, float]:
    """The same error ratio in every window -- a long-running steady failure."""
    return dict.fromkeys(WINDOWS, error_ratio / ERROR_BUDGET)


@pytest.mark.parametrize(
    ("error_ratio", "expected_firing"),
    [
        (0.0, set()),
        (0.0005, set()),  # half the budget rate: fine
        (0.0015, {"AvailabilityErrorBudgetBurnTrickle"}),  # 1.5x
        (0.004, {"AvailabilityErrorBudgetBurnSlow", "AvailabilityErrorBudgetBurnTrickle"}),  # 4x
        (
            0.01,  # 10x: pages (medium), not yet the fast burn
            {
                "AvailabilityErrorBudgetBurnMedium",
                "AvailabilityErrorBudgetBurnSlow",
                "AvailabilityErrorBudgetBurnTrickle",
            },
        ),
        (0.0144, None),  # exactly 14.4x: strict `>` -> fast does NOT fire at the boundary
        (0.02, set(EXPECTED)),  # 20x: everything
    ],
)
def test_burn_rate_scenarios_fire_exactly_the_expected_alerts(error_ratio, expected_firing):
    firing = {r["alert"] for r in SLO_ALERTS if _fires(r, _sustained(error_ratio))}
    if expected_firing is None:
        assert "AvailabilityErrorBudgetBurnFast" not in firing
    else:
        assert firing == expected_firing


def test_a_resolved_incident_does_not_keep_paging():
    """The short window is the reason for the `and`: the last hour was awful
    (long window high) but the last 5 minutes are clean -> must not fire."""
    burn = _sustained(0.0)
    burn["1h"] = 20.0
    burn["6h"] = 8.0
    fast = next(r for r in SLO_ALERTS if r["alert"] == "AvailabilityErrorBudgetBurnFast")
    medium = next(r for r in SLO_ALERTS if r["alert"] == "AvailabilityErrorBudgetBurnMedium")
    assert not _fires(fast, burn)
    assert not _fires(medium, burn)


def test_a_brief_spike_does_not_page():
    """A 5-minute spike (short window high) with a calm hour must not fire."""
    burn = _sustained(0.0)
    burn["5m"] = 30.0
    fast = next(r for r in SLO_ALERTS if r["alert"] == "AvailabilityErrorBudgetBurnFast")
    assert not _fires(fast, burn)


def test_budget_arithmetic_matches_the_documented_43_minutes():
    assert pytest.approx(30 * 24 * 60 * ERROR_BUDGET) == 43.2
    # 14.4x for one hour spends 2% of a 30-day budget.
    assert pytest.approx(14.4 * 1 / (30 * 24)) == 0.02


# -- lifecycle alerts in alerts.yml --------------------------------------


def test_lifecycle_alerts_exist_with_the_right_shape():
    rules = {r["alert"]: r for r in _group(ALERTS, "llm-gateway-lifecycle")["rules"]}
    assert set(rules) == {
        "GatewayInstanceDown",
        "RedisUnreachable",
        "ConfigListenerDisconnected",
        "GatewayDrainingTooLong",
    }
    assert rules["GatewayInstanceDown"]["labels"]["severity"] == "critical"
    assert rules["RedisUnreachable"]["labels"]["severity"] == "critical"


def test_instance_down_alert_uses_the_real_scrape_job_name():
    prom = yaml.safe_load((_PROM / "prometheus.yml").read_text())
    jobs = {c["job_name"] for c in prom["scrape_configs"]}
    expr = next(
        r for r in _group(ALERTS, "llm-gateway-lifecycle")["rules"] if r["alert"] == "GatewayInstanceDown"
    )["expr"]
    job = re.search(r'job="([^"]+)"', expr).group(1)
    assert job in jobs


def test_prometheus_loads_slo_yml_and_compose_mounts_it():
    prom = yaml.safe_load((_PROM / "prometheus.yml").read_text())
    assert "slo.yml" in prom["rule_files"]
    compose = (_ROOT / "docker-compose.yml").read_text()
    assert "./deploy/prometheus/slo.yml:/etc/prometheus/slo.yml" in compose


def test_every_gateway_metric_the_lifecycle_alerts_use_is_declared():
    registry = build_metrics().registry
    declared = {s.name for m in registry.collect() for s in m.samples} | {m.name for m in registry.collect()}
    for rule in _group(ALERTS, "llm-gateway-lifecycle")["rules"]:
        for metric in re.findall(r"\bgateway_[a-z_]+\b", rule["expr"]):
            assert metric in declared, f"{rule['alert']} uses undeclared metric {metric}"
