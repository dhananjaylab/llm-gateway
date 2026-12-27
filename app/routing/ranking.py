"""
Advisory route report logic (Phase 12c). Pure functions: no I/O, no Redis, nothing that can change routing.

Input is the shadow-pair stream (Phase 12a), grouped by (route, candidate). Output is ADVICE for a human, in
four classes. The wording is deliberately never "switch": the strongest thing this can say is that a candidate
is worth a canary (Phase 12b), because promotion is a human decision (scoping doc G2) and whole-population
quality is only ever observed on a sample, with heuristics unless the judge is calibrated.

    do_not_switch          a scorer shows the candidate worse (paired CI entirely above zero)
    insufficient_evidence  too few pairs to say, or fewer than the pairs needed to see the regression
                           that matters -- silence here is not safety
    canary_candidate       no regression detected with enough pairs AND it is cheaper/faster by margin
    no_clear_benefit       no regression detected but nothing gained, or the gain is offset by a cost/latency
                           penalty
"""

from __future__ import annotations

import json
from collections import defaultdict

from app.routing.compare import DEFAULT_DELTA, MIN_PAIRS, build_report

DO_NOT_SWITCH = "do_not_switch"
INSUFFICIENT = "insufficient_evidence"
CANARY_CANDIDATE = "canary_candidate"
NO_BENEFIT = "no_clear_benefit"

ORDER = {CANARY_CANDIDATE: 0, NO_BENEFIT: 1, INSUFFICIENT: 2, DO_NOT_SWITCH: 3}

BENEFIT_RATIO = 0.9  # cost or latency at most 90% of the primary's counts as a benefit
PENALTY_COST_RATIO = 1.1
PENALTY_LATENCY_RATIO = 1.3


def _parse_scores(raw: object) -> dict[str, float]:
    d = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(d, dict):
        raise TypeError("scores must be a dict")
    return {str(k): float(v) for k, v in d.items()}


def parse_pair(fields: dict) -> dict | None:
    """One shadow-pair record (stream fields or a JSONL object) -> a pair dict for `build_report`; None if
    it is malformed. Scores may be dicts or JSON strings."""
    try:
        out = {
            "scores_primary": _parse_scores(fields["scores_primary"]),
            "scores_candidate": _parse_scores(fields["scores_candidate"]),
            "latency_ms_primary": float(fields["latency_ms_primary"]),
            "latency_ms_candidate": float(fields["latency_ms_candidate"]),
        }
        for k in ("cost_primary", "cost_candidate"):
            if fields.get(k) is not None:
                out[k] = float(fields[k])
        return out
    except (KeyError, ValueError, TypeError):
        return None


def group_pairs(records: list[dict]) -> tuple[dict[tuple[str, str], list[dict]], int]:
    """Group records by (route, rule_candidate). Returns (groups, malformed_count)."""
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    bad = 0
    for rec in records:
        route, cand = rec.get("route"), rec.get("rule_candidate")
        pair = parse_pair(rec)
        if not route or not cand or pair is None:
            bad += 1
            continue
        groups[(route, cand)].append(pair)
    return dict(groups), bad


def advise(report: dict) -> dict:
    """Classify one `build_report` result."""
    n = report["n_pairs"]
    scorers = report["scorers"]
    cost = report["cost_ratio"]
    lat = (report["latency_ratio"] or {}).get("median")
    worse = sorted(k for k, v in scorers.items() if v["verdict"] == "candidate_worse")
    needed = max((v["pairs_needed_for_delta"] or 0 for v in scorers.values()), default=0)
    reasons: list[str] = []

    if worse:
        cls = DO_NOT_SWITCH
        reasons.append(f"candidate is measurably worse on: {', '.join(worse)}")
    elif n < MIN_PAIRS or not scorers:
        cls = INSUFFICIENT
        reasons.append(f"{n} pairs; at least {MIN_PAIRS} are needed before any verdict")
    elif n < needed:
        cls = INSUFFICIENT
        reasons.append(
            f"{n} pairs; {needed} are needed to see a {report['delta_for_pairs_needed']:.0%} regression"
        )
    else:
        benefit = (cost is not None and cost <= BENEFIT_RATIO) or (lat is not None and lat <= BENEFIT_RATIO)
        penalty = (cost is not None and cost >= PENALTY_COST_RATIO) or (
            lat is not None and lat >= PENALTY_LATENCY_RATIO
        )
        if benefit and not penalty:
            cls = CANARY_CANDIDATE
            reasons.append("no quality regression detected with enough pairs, and it is cheaper or faster")
        else:
            cls = NO_BENEFIT
            reasons.append(
                "a cost or latency penalty offsets the gain" if benefit else "no cost or latency gain"
            )
    return {
        "advice": cls,
        "reasons": reasons,
        "n_pairs": n,
        "pairs_needed": needed or None,
        "cost_ratio": cost,
        "latency_ratio_median": lat,
        "judge_pairs": report["judge_pairs"],
    }


def build_ranking(records: list[dict], *, delta: float = DEFAULT_DELTA, seed: int = 1) -> dict:
    groups, malformed = group_pairs(records)
    rows = []
    for (route, cand), pairs in groups.items():
        rep = build_report(pairs, delta=delta, seed=seed)
        rows.append({"route": route, "candidate": cand, **advise(rep), "report": rep})
    rows.sort(
        key=lambda r: (
            ORDER[r["advice"]],
            r["cost_ratio"] if r["cost_ratio"] is not None else float("inf"),
            r["route"],
            r["candidate"],
        )
    )
    return {
        "rows": rows,
        "malformed_records": malformed,
        "caveats": [
            "Advisory only. Nothing here changes routing; promotion is always a human decision.",
            "Scores come from a sample of mirrored traffic; heuristic scorers only unless judge_pairs > 0.",
            "canary_candidate means 'worth a canary', not 'safe to switch'.",
        ],
    }
