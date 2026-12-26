"""Phase 12b: evals.canary_plan arithmetic and CLI."""

from __future__ import annotations

import json

import pytest

from evals.canary_plan import main, plan


def _p(**kw):
    base = {
        "baseline_bad_rate": 0.05,
        "min_regression": 0.05,
        "weight": 0.05,
        "eval_sample_rate": 0.02,
        "requests_per_day": 40_000,
    }
    base.update(kw)
    return plan(**base)


def test_matches_the_scoping_documents_worked_example():
    p = _p()
    assert p["scored_samples_needed_per_arm"] == 456
    assert p["total_route_requests_needed"] == 456_000  # 456 / 2% / 5%
    assert p["route_requests_until_guard_quality_trigger_can_act"] == 100_000
    assert p["route_requests_until_error_and_latency_triggers_can_act"] == 1_000


def test_a_higher_sampling_rate_or_weight_shortens_the_wait_proportionally():
    assert _p(eval_sample_rate=0.25)["total_route_requests_needed"] == 36_480
    assert _p(weight=0.10)["total_route_requests_needed"] == 228_000


def test_the_minimum_duration_is_a_floor_on_days():
    p = _p(requests_per_day=10_000_000)
    assert (
        p["days"]["to_detect_min_regression"] == 1.0
        and p["days"]["until_guard_quality_trigger_can_act"] == 1.0
    )


def test_a_quiet_route_is_told_so_instead_of_being_left_to_look_safe():
    p = _p(requests_per_day=2_000)
    assert p["days"]["to_detect_min_regression"] == pytest.approx(228.0)
    assert any("raise the weight" in w for w in p["warnings"])


def test_a_zero_baseline_is_floored_and_flagged():
    p = _p(baseline_bad_rate=0.0)
    assert p["scored_samples_needed_per_arm"] > 0 and any("floored" in w for w in p["warnings"])


def test_cli_text_json_and_errors(capsys):
    assert (
        main(["--baseline-bad-rate", "0.05", "--min-regression", "0.05", "--requests-per-day", "40000"]) == 0
    )
    assert "456,000" in capsys.readouterr().out
    assert main(["--baseline-bad-rate", "0.05", "--min-regression", "0.05", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["scored_samples_needed_per_arm"] == 456
    for bad in (
        ["--baseline-bad-rate", "1.5", "--min-regression", "0.05"],
        ["--baseline-bad-rate", "0.05", "--min-regression", "0"],
        ["--baseline-bad-rate", "0.05", "--min-regression", "0.05", "--weight", "0"],
        ["--baseline-bad-rate", "0.05", "--min-regression", "0.05", "--requests-per-day", "-1"],
    ):
        assert main(bad) == 2
