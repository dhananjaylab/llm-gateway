"""Phase 11c-2: app/quality/stats.py against hand-computed values and simulations."""

from __future__ import annotations

import math
import random

import pytest

from app.quality.stats import (
    bootstrap_kappa,
    confusion,
    corrected_bad_rate,
    kappa,
    rogan_gladen,
    spearman,
    wilson,
)


def test_wilson_matches_textbook_values():
    lo, hi = wilson(15, 30)
    assert (lo, hi) == pytest.approx((0.3315, 0.6685), abs=1e-4)
    assert wilson(0, 30) == pytest.approx((0.0, 0.1135), abs=1e-4)
    assert wilson(30, 30) == pytest.approx((0.8865, 1.0), abs=1e-4)
    assert wilson(0, 0) == (0.0, 1.0)  # no data: no information, not "zero"


def test_wilson_coverage_is_near_nominal_in_simulation():
    rng = random.Random(7)
    n, p, trials, hit = 60, 0.2, 2000, 0
    for _ in range(trials):
        k = sum(rng.random() < p for _ in range(n))
        lo, hi = wilson(k, n)
        hit += lo <= p <= hi
    assert 0.93 <= hit / trials <= 0.97


def test_kappa_known_tables():
    assert kappa(40, 10, 10, 40) == pytest.approx(0.6)  # po .8, pe .5
    assert kappa(50, 0, 0, 50) == pytest.approx(1.0)
    assert kappa(25, 25, 25, 25) == pytest.approx(0.0)
    assert kappa(0, 0, 0, 0) is None
    assert kappa(10, 0, 0, 0) is None  # everyone in one cell: chance agreement is 1


def test_confusion_counts_bad_as_the_positive_class():
    h = [True, True, False, False, True]
    j = [True, False, True, False, True]
    assert confusion(h, j) == (2, 1, 1, 1)


def test_bootstrap_kappa_is_seeded_and_brackets_the_point_estimate():
    rng = random.Random(1)
    h = [rng.random() < 0.5 for _ in range(100)]
    j = [x if rng.random() < 0.85 else not x for x in h]
    a = bootstrap_kappa(h, j, seed=3)
    assert a == bootstrap_kappa(h, j, seed=3)
    assert a != bootstrap_kappa(h, j, seed=4)
    point = kappa(*confusion(h, j))
    assert a[0] < point < a[1] and a[1] - a[0] < 0.4


def test_bootstrap_kappa_refuses_when_undefined_most_of_the_time():
    assert bootstrap_kappa([True] * 20, [True] * 20) is None
    assert bootstrap_kappa([], []) is None


def test_spearman_known_values_and_ties():
    assert spearman([1, 2, 3, 4, 5], [10, 20, 30, 40, 50]) == pytest.approx(1.0)
    assert spearman([1, 2, 3, 4, 5], [5, 4, 3, 2, 1]) == pytest.approx(-1.0)
    assert spearman([1, 2, 3, 4], [1, 1, 2, 2]) == pytest.approx(0.8944, abs=1e-3)  # average ranks
    assert spearman([1, 1, 1], [1, 2, 3]) is None
    assert spearman([1, 2], [1, 2]) is None


def test_rogan_gladen_point_estimate_and_chance_judge():
    # observed 15%, sens = spec = 90%: (0.15 + 0.9 - 1) / (0.9 + 0.9 - 1) = 0.0625
    assert rogan_gladen(0.15, 0.9, 0.9) == pytest.approx(0.0625)
    assert rogan_gladen(0.5, 0.5, 0.5) is None  # a coin flip says nothing
    assert rogan_gladen(0.0, 0.9, 0.9) == 0.0  # clamped, never negative
    assert rogan_gladen(1.0, 0.9, 0.9) == 1.0


def test_correction_recovers_the_true_rate_in_simulation():
    """Judge with sens .85 / spec .90 over traffic that is truly 12% bad: the raw rate is biased,
    the corrected rate and its interval are not."""
    rng = random.Random(11)
    true_p, sens, spec, n = 0.12, 0.85, 0.90, 4000
    bad = sum((rng.random() < sens) if rng.random() < true_p else (rng.random() < 1 - spec) for _ in range(n))
    out = corrected_bad_rate(observed_bad=bad, observed_n=n, tp=85, fn=15, fp=10, tn=90)
    assert out["observed"] > 0.17  # the raw judge rate overstates the problem
    assert out["ci_low"] <= true_p <= out["ci_high"]
    assert abs(out["corrected"] - true_p) < 0.03


def test_correction_refuses_a_near_chance_judge_and_empty_inputs():
    assert corrected_bad_rate(observed_bad=10, observed_n=100, tp=26, fn=24, fp=24, tn=26) is None
    assert corrected_bad_rate(observed_bad=0, observed_n=0, tp=40, fn=10, fp=5, tn=45) is None
    assert corrected_bad_rate(observed_bad=1, observed_n=10, tp=0, fn=0, fp=5, tn=45) is None


def test_correction_interval_widens_as_the_calibration_set_shrinks():
    big = corrected_bad_rate(observed_bad=30, observed_n=200, tp=170, fn=30, fp=20, tn=180)
    small = corrected_bad_rate(observed_bad=30, observed_n=200, tp=34, fn=6, fp=4, tn=36)
    assert (small["ci_high"] - small["ci_low"]) > (big["ci_high"] - big["ci_low"])


def test_correction_is_deterministic():
    kw = {"observed_bad": 30, "observed_n": 200, "tp": 45, "fn": 5, "fp": 5, "tn": 45}
    assert corrected_bad_rate(**kw) == corrected_bad_rate(**kw)
    assert all(math.isfinite(v) for v in corrected_bad_rate(**kw).values())


def test_a_judge_barely_better_than_chance_is_refused_even_with_a_huge_calibration_set():
    """sensitivity + specificity - 1 = 0.06: the correction would multiply noise by ~17, so no number."""
    assert corrected_bad_rate(observed_bad=30, observed_n=200, tp=5300, fn=4700, fp=4700, tn=5300) is None
    assert corrected_bad_rate(observed_bad=30, observed_n=200, tp=5800, fn=4200, fp=4200, tn=5800) is not None


def test_sensitivity_uncertainty_alone_widens_the_interval():
    """Specificity is pinned (huge, error-free); only the number of bad examples differs."""
    kw = {"observed_bad": 30000, "observed_n": 200000, "fp": 0, "tn": 100000}  # live rate pinned
    few = corrected_bad_rate(tp=34, fn=6, **kw)
    many = corrected_bad_rate(tp=3400, fn=600, **kw)
    assert (few["ci_high"] - few["ci_low"]) > 3 * (many["ci_high"] - many["ci_low"])
