"""Phase 12a: pure paired-comparison maths (app/routing/compare.py)."""

from __future__ import annotations

import math

import pytest

from app.routing.compare import (
    MIN_PAIRS,
    build_report,
    is_bad,
    mcnemar_exact_p,
    paired_diff_ci,
    pairs_needed,
)


def _pairs(n_ok_ok, n_ok_bad, n_bad_ok, n_bad_bad, scorer="format"):
    out = []
    for p, c, k in ((1.0, 1.0, n_ok_ok), (1.0, 0.0, n_ok_bad), (0.0, 1.0, n_bad_ok), (0.0, 0.0, n_bad_bad)):
        out += [{"scores_primary": {scorer: p}, "scores_candidate": {scorer: c}} for _ in range(k)]
    return out


def test_bad_is_defined_like_the_alerts():
    assert is_bad("format", 0.0) and not is_bad("format", 1.0)
    assert is_bad("judge", 0.25) and not is_bad("judge", 0.5)


def test_mcnemar_known_values():
    assert mcnemar_exact_p(0, 0) == 1.0
    assert mcnemar_exact_p(5, 5) == 1.0
    assert mcnemar_exact_p(0, 10) == pytest.approx(2 * (1 / 1024))
    assert mcnemar_exact_p(10, 0) == mcnemar_exact_p(0, 10)


def test_pairs_needed_matches_the_scoping_table():
    # scoping doc G6: p=5% -> 2850 / 456 / 114 at delta 2 / 5 / 10 points
    assert pairs_needed(0.05, 0.02) == 2850
    assert pairs_needed(0.05, 0.05) == 456
    assert pairs_needed(0.05, 0.10) == 114
    assert pairs_needed(0.0, 0.05) == math.ceil(1.5 * 16 * 0.01 * 0.99 / 0.0025)  # floored, never 0
    assert pairs_needed(0.1, 0.0) is None


def test_ci_is_deterministic_and_brackets_the_point_estimate():
    pb = [False] * 80 + [True] * 20
    cb = [False] * 60 + [True] * 40
    a = paired_diff_ci(pb, cb)
    assert a == paired_diff_ci(pb, cb)
    assert a[0] < 0.2 < a[1]


def test_a_clearly_worse_candidate_is_called_worse():
    rep = build_report(_pairs(60, 30, 2, 8))
    s = rep["scorers"]["format"]
    assert s["verdict"] == "candidate_worse"
    assert s["bad_rate_diff"] == pytest.approx(0.28)
    assert s["primary_ok_candidate_bad"] == 30 and s["primary_bad_candidate_ok"] == 2
    assert s["mcnemar_p"] < 0.001


def test_a_clearly_better_candidate_is_called_better():
    assert build_report(_pairs(60, 2, 30, 8))["scorers"]["format"]["verdict"] == "candidate_better"


def test_small_samples_never_get_a_verdict():
    rep = build_report(_pairs(MIN_PAIRS - 6, 5, 0, 0))
    assert rep["scorers"]["format"]["n"] == MIN_PAIRS - 1
    assert rep["scorers"]["format"]["verdict"] == "insufficient_data"


def test_no_difference_is_not_equivalence_and_says_how_many_pairs_would_tell():
    s = build_report(_pairs(80, 5, 5, 10))["scorers"]["format"]
    assert s["verdict"] == "no_significant_difference"
    assert s["pairs_needed_for_delta"] == pairs_needed(0.15, 0.05)


def test_only_scorers_on_both_arms_are_compared_and_judge_is_counted():
    pairs = [
        {"scores_primary": {"format": 1.0, "judge": 0.75}, "scores_candidate": {"format": 1.0}},
        {"scores_primary": {"format": 1.0, "judge": 0.75}, "scores_candidate": {"format": 1.0, "judge": 0.5}},
    ]
    rep = build_report(pairs)
    assert rep["scorers"]["judge"]["n"] == 1 and rep["scorers"]["format"]["n"] == 2
    assert rep["judge_pairs"] == 1


def test_latency_and_cost_ratios_are_paired_candidate_over_primary():
    pairs = [
        {
            "scores_primary": {"format": 1.0},
            "scores_candidate": {"format": 1.0},
            "latency_ms_primary": 100.0,
            "latency_ms_candidate": 200.0,
            "cost_primary": 0.01,
            "cost_candidate": 0.03,
        }
        for _ in range(3)
    ]
    rep = build_report(pairs)
    assert rep["latency_ratio"]["median"] == 2.0
    assert rep["cost_ratio"] == pytest.approx(3.0)


def test_an_empty_report_is_well_formed():
    rep = build_report([])
    assert rep["n_pairs"] == 0 and rep["scorers"] == {} and rep["latency_ratio"] is None
