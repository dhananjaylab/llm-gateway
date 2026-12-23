"""
Small, dependency-free statistics for judge calibration and the cache audit (Phase 11c-2).

Everything here is pure and deterministic (seeded where it samples). It is shared by the
offline tools (`python -m evals.calibrate`, `evals.cache_audit`) and by the admin API that
turns a recorded calibration into a corrected bad-rate, so both use the same arithmetic.
No function logs or keeps content: inputs are labels, scores and counts.
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence

Z95 = 1.959963984540054


def wilson(k: int, n: int, z: float = Z95) -> tuple[float, float]:
    """Wilson score interval for a proportion k/n. (0, 1) when n == 0 (no information)."""
    if n <= 0:
        return 0.0, 1.0
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(centre - half, 0.0), min(centre + half, 1.0)


def kappa(tp: int, fn: int, fp: int, tn: int) -> float | None:
    """Cohen's kappa from a 2x2 table (rows: human bad/good, columns: judge bad/good).
    None when undefined (empty table, or chance agreement is 1)."""
    n = tp + fn + fp + tn
    if n == 0:
        return None
    po = (tp + tn) / n
    pe = ((tp + fn) * (tp + fp) + (fp + tn) * (fn + tn)) / (n * n)
    if pe >= 1.0:
        return None
    return (po - pe) / (1 - pe)


def confusion(human_bad: Sequence[bool], judge_bad: Sequence[bool]) -> tuple[int, int, int, int]:
    """(tp, fn, fp, tn) with 'bad' as the positive class."""
    tp = sum(h and j for h, j in zip(human_bad, judge_bad, strict=True))
    fn = sum(h and not j for h, j in zip(human_bad, judge_bad, strict=True))
    fp = sum((not h) and j for h, j in zip(human_bad, judge_bad, strict=True))
    tn = sum((not h) and (not j) for h, j in zip(human_bad, judge_bad, strict=True))
    return tp, fn, fp, tn


def bootstrap_kappa(
    human_bad: Sequence[bool], judge_bad: Sequence[bool], *, resamples: int = 1000, seed: int = 1
) -> tuple[float, float] | None:
    """Percentile 95% interval for kappa by resampling items. Seeded, so reruns agree.
    Resamples where kappa is undefined are skipped; None if too many are."""
    n = len(human_bad)
    if n == 0:
        return None
    rng = random.Random(seed)
    vals: list[float] = []
    for _ in range(resamples):
        idx = [rng.randrange(n) for _ in range(n)]
        k = kappa(*confusion([human_bad[i] for i in idx], [judge_bad[i] for i in idx]))
        if k is not None:
            vals.append(k)
    if len(vals) < resamples * 0.9:
        return None
    vals.sort()
    lo = vals[int(0.025 * len(vals))]
    hi = vals[min(int(0.975 * len(vals)), len(vals) - 1)]
    return lo, hi


def _ranks(xs: Sequence[float]) -> list[float]:
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    ranks = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        avg = (i + j) / 2 + 1
        for t in range(i, j + 1):
            ranks[order[t]] = avg
        i = j + 1
    return ranks


def spearman(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """Spearman rank correlation (average ranks for ties); None if undefined."""
    if len(xs) != len(ys) or len(xs) < 3:
        return None
    rx, ry = _ranks(xs), _ranks(ys)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    sxy = sum((a - mx) * (b - my) for a, b in zip(rx, ry, strict=True))
    sxx = sum((a - mx) ** 2 for a in rx)
    syy = sum((b - my) ** 2 for b in ry)
    if sxx == 0 or syy == 0:
        return None
    return sxy / math.sqrt(sxx * syy)


def rogan_gladen(observed: float, sensitivity: float, specificity: float) -> float | None:
    """Corrected prevalence of 'bad' given the judge's observed bad-rate and its measured
    sensitivity / specificity. None when the judge is at or below chance (denominator <= 0).
    Clamped to [0, 1]."""
    denom = sensitivity + specificity - 1.0
    if denom <= 0:
        return None
    return min(max((observed + specificity - 1.0) / denom, 0.0), 1.0)


def corrected_bad_rate(
    *,
    observed_bad: int,
    observed_n: int,
    tp: int,
    fn: int,
    fp: int,
    tn: int,
    draws: int = 2000,
    seed: int = 1,
    min_denominator: float = 0.1,
) -> dict | None:
    """Rogan-Gladen corrected bad-rate with a 95% interval that carries BOTH the sampling noise of
    the live scores and the uncertainty of the calibration set (sensitivity and specificity are
    drawn from Beta posteriors, uniform prior). Returns None, with no number, when the judge is too
    close to chance for a correction to mean anything."""
    n_bad, n_good = tp + fn, fp + tn
    if observed_n <= 0 or n_bad <= 0 or n_good <= 0:
        return None
    sens, spec = tp / n_bad, tn / n_good
    if sens + spec - 1.0 < min_denominator:
        return None
    rng = random.Random(seed)
    out: list[float] = []
    for _ in range(draws):
        obs = rng.betavariate(observed_bad + 1, observed_n - observed_bad + 1)
        s = rng.betavariate(tp + 1, fn + 1)
        t = rng.betavariate(tn + 1, fp + 1)
        if s + t - 1.0 < min_denominator / 2:
            continue
        out.append(rogan_gladen(obs, s, t) or 0.0)
    if len(out) < draws * 0.9:
        return None
    out.sort()
    point = rogan_gladen(observed_bad / observed_n, sens, spec)
    return {
        "observed": observed_bad / observed_n,
        "corrected": point,
        "ci_low": out[int(0.025 * len(out))],
        "ci_high": out[min(int(0.975 * len(out)), len(out) - 1)],
    }
