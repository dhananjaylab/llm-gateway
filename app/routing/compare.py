"""
Paired shadow comparison (Phase 12a, decisions G5/G6/G10). Pure functions over the pair records
written to `shadow:pairs`; no I/O, deterministic (bootstrap is seeded).

A pair is one request answered twice: by the primary (what the client got) and by the candidate (a
discarded replay), both scored with the SAME scorers. We compare PAIRS, not two means: the same prompts
sit on both sides, which removes prompt difficulty as a source of noise.

`bad` is defined exactly as in the alerts: score 0 for the binary heuristic scorers, score <= 0.25 for the
judge. The headline number per scorer is the paired difference in bad-rate (candidate minus primary):
positive means the candidate fails more often. "No significant difference" is NOT "equivalent": the report
says how many pairs it would take to see a regression of a chosen size.

Not measured here: whether either answer is actually right (only the scorers' view of it), anything about
streaming, and tool-calling requests (never mirrored).
"""

from __future__ import annotations

import math
import random
import statistics
from collections.abc import Sequence

from app.quality.calibration import JUDGE_BAD_CUTOFF

BINARY_SCORERS = ("format", "truncation", "json_validity", "refusal")
MIN_PAIRS = 30
DEFAULT_DELTA = 0.05


def is_bad(scorer: str, value: float) -> bool:
    return value <= JUDGE_BAD_CUTOFF if scorer == "judge" else value <= 0.0


def mcnemar_exact_p(b: int, c: int) -> float:
    """Two-sided exact McNemar (sign) test on the discordant pairs: b = primary ok / candidate bad,
    c = primary bad / candidate ok. 1.0 when there are no discordant pairs."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / 2.0**n
    return min(1.0, 2.0 * tail)


def paired_diff_ci(
    primary_bad: Sequence[bool], cand_bad: Sequence[bool], *, resamples: int = 2000, seed: int = 1
) -> tuple[float, float]:
    """Percentile 95% bootstrap interval for mean(cand_bad) - mean(primary_bad), resampling PAIRS."""
    n = len(primary_bad)
    diffs = [int(c) - int(p) for p, c in zip(primary_bad, cand_bad, strict=True)]
    rng = random.Random(seed)
    means = sorted(sum(diffs[rng.randrange(n)] for _ in range(n)) / n for _ in range(resamples))
    return means[int(0.025 * resamples)], means[min(int(0.975 * resamples), resamples - 1)]


def pairs_needed(baseline_bad_rate: float, delta: float) -> int | None:
    """Per-arm sample size to detect a bad-rate shift of `delta` (80% power, 5% significance, 1.5x buffer
    for real-traffic variance): n = 1.5 * 16 * p(1-p) / delta^2. None if the inputs make it meaningless."""
    if not 0 < delta < 1 or not 0 <= baseline_bad_rate <= 1:
        return None
    p = min(max(baseline_bad_rate, 0.01), 0.99)  # a 0% observed rate still needs a plausible floor
    return math.ceil(1.5 * 16 * p * (1 - p) / (delta * delta))


def _verdict(n: int, lo: float, hi: float) -> str:
    if n < MIN_PAIRS:
        return "insufficient_data"
    if lo > 0:
        return "candidate_worse"
    if hi < 0:
        return "candidate_better"
    return "no_significant_difference"


def _ratio_stats(ratios: list[float]) -> dict | None:
    if not ratios:
        return None
    ordered = sorted(ratios)
    return {
        "median": statistics.median(ordered),
        "p95": ordered[min(int(0.95 * len(ordered)), len(ordered) - 1)],
        "n": len(ordered),
    }


def build_report(pairs: list[dict], *, delta: float = DEFAULT_DELTA, seed: int = 1) -> dict:
    """`pairs`: dicts with scores_primary / scores_candidate (name -> float) and optional
    latency_ms_* / cost_* / judge fields. Only scorers present on BOTH arms of a pair are compared."""
    per_scorer: dict[str, dict] = {}
    names = sorted({k for p in pairs for k in p["scores_primary"] if k in p["scores_candidate"]})
    for name in names:
        rows = [
            (p["scores_primary"][name], p["scores_candidate"][name])
            for p in pairs
            if name in p["scores_primary"] and name in p["scores_candidate"]
        ]
        n = len(rows)
        pb = [is_bad(name, a) for a, _ in rows]
        cb = [is_bad(name, b) for _, b in rows]
        b = sum((not x) and y for x, y in zip(pb, cb, strict=True))  # primary ok, candidate bad
        c = sum(x and (not y) for x, y in zip(pb, cb, strict=True))  # primary bad, candidate ok
        diff = (sum(cb) - sum(pb)) / n
        lo, hi = paired_diff_ci(pb, cb, seed=seed) if n else (0.0, 0.0)
        per_scorer[name] = {
            "n": n,
            "primary_bad_rate": sum(pb) / n,
            "candidate_bad_rate": sum(cb) / n,
            "bad_rate_diff": diff,
            "diff_ci_low": lo,
            "diff_ci_high": hi,
            "primary_ok_candidate_bad": b,
            "primary_bad_candidate_ok": c,
            "mcnemar_p": mcnemar_exact_p(b, c),
            "mean_score_diff": statistics.fmean(y - x for x, y in rows),
            "verdict": _verdict(n, lo, hi),
            "pairs_needed_for_delta": pairs_needed(sum(pb) / n, delta),
        }
    lat = _ratio_stats(
        [
            p["latency_ms_candidate"] / p["latency_ms_primary"]
            for p in pairs
            if p.get("latency_ms_primary") and p.get("latency_ms_candidate") is not None
        ]
    )
    cost_pairs = [
        (p["cost_primary"], p["cost_candidate"])
        for p in pairs
        if p.get("cost_primary") is not None and p.get("cost_candidate") is not None
    ]
    primary_cost = sum(a for a, _ in cost_pairs)
    cand_cost = sum(b for _, b in cost_pairs)
    judged = sum(1 for p in pairs if "judge" in p["scores_primary"] and "judge" in p["scores_candidate"])
    return {
        "n_pairs": len(pairs),
        "scorers": per_scorer,
        "latency_ratio": lat,  # candidate / primary, paired
        "cost_ratio": (cand_cost / primary_cost) if primary_cost > 0 else None,
        "judge_pairs": judged,
        "delta_for_pairs_needed": delta,
        "notes": [
            "Bad-rate difference is candidate minus primary: positive = the candidate fails more often.",
            "no_significant_difference is not equivalence; see pairs_needed_for_delta.",
            *(
                []
                if judged
                else ["No judge scores in these pairs (judge off or uncalibrated): heuristics only."]
            ),
        ],
    }
