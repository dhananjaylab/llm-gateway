"""
python -m evals.canary_plan --baseline-bad-rate 0.05 --min-regression 0.05 --requests-per-day 40000 [options]

How long a canary has to run before the rollback guard (Phase 12b) can say anything about quality, from
numbers
you supply. It exists to stop two mistakes: starting a canary on a route that is too quiet to ever reach
a quality
verdict (and then reading silence as safety), and setting a weight so low that the answer arrives after the
decision was due.

What it calculates, per arm (canary arms are different requests, so this is the UNPAIRED sample size):
    scored samples needed  n = 1.5 * 16 * p(1-p) / delta^2     (80% power, 5% significance, 1.5x buffer)
    requests the candidate arm must see = n / EVAL_BASE_SAMPLE_RATE (only sampled requests are scored)
    total route requests = that / canary weight
and, from --requests-per-day, how many days that takes (never fewer than the minimum duration).

It also shows when the cheaper triggers become able to act: the error-rate and latency triggers need
`min_samples_error` / `min_samples_latency` candidate requests, far fewer than a quality verdict.

Reading it: the guard's own quality trigger acts on 100 scored samples per arm, so it catches LARGE
regressions
early; the sample size here is what it takes to detect the SMALL regression you named. A canary that has not
reached it has not shown the candidate is as good, only that it has not been shown worse.

This is arithmetic on your assumptions. It does not look at any traffic.

Exit codes: 0 plan produced, 2 usage error.
"""

from __future__ import annotations

import argparse
import json
import math
import sys

from app.routing.compare import pairs_needed

DEFAULT_MIN_DURATION_HOURS = 24.0


def plan(
    *,
    baseline_bad_rate: float,
    min_regression: float,
    weight: float,
    eval_sample_rate: float,
    requests_per_day: float | None,
    min_samples_error: int = 50,
    min_samples_latency: int = 50,
    min_samples_quality: int = 100,
    min_duration_hours: float = DEFAULT_MIN_DURATION_HOURS,
) -> dict:
    n = pairs_needed(baseline_bad_rate, min_regression)
    cand_requests = math.ceil(n / eval_sample_rate)
    total_requests = math.ceil(cand_requests / weight)
    guard_quality_requests = math.ceil(math.ceil(min_samples_quality / eval_sample_rate) / weight)
    cheap_requests = math.ceil(max(min_samples_error, min_samples_latency) / weight)
    out = {
        "inputs": {
            "baseline_bad_rate": baseline_bad_rate,
            "min_regression": min_regression,
            "weight": weight,
            "eval_sample_rate": eval_sample_rate,
            "requests_per_day": requests_per_day,
        },
        "scored_samples_needed_per_arm": n,
        "candidate_requests_needed": cand_requests,
        "total_route_requests_needed": total_requests,
        "route_requests_until_guard_quality_trigger_can_act": guard_quality_requests,
        "route_requests_until_error_and_latency_triggers_can_act": cheap_requests,
        "min_duration_hours": min_duration_hours,
        "days": None,
        "warnings": [],
    }
    if requests_per_day:
        days = max(total_requests / requests_per_day, min_duration_hours / 24.0)
        out["days"] = {
            "to_detect_min_regression": round(days, 2),
            "until_guard_quality_trigger_can_act": round(
                max(guard_quality_requests / requests_per_day, min_duration_hours / 24.0), 2
            ),
            "until_error_and_latency_triggers_can_act": round(cheap_requests / requests_per_day, 2),
        }
        if days > 14:
            out["warnings"].append(
                f"{days:.0f} days at this weight: raise the weight (cap ROUTING_CANARY_MAX_WEIGHT), raise "
                "EVAL_BASE_SAMPLE_RATE for this route, or accept guarding on error rate and latency only."
            )
        if cheap_requests / requests_per_day > 1:
            out["warnings"].append("even the error and latency triggers need more than a day of traffic.")
    else:
        out["warnings"].append("no --requests-per-day given: durations not estimated.")
    if baseline_bad_rate < 0.01:
        out["warnings"].append("baseline bad rate below 1% was floored at 1% for the calculation.")
    return out


def render(p: dict) -> str:
    i = p["inputs"]
    lines = [
        "Canary plan",
        f"  baseline bad rate {i['baseline_bad_rate']:.1%}, smallest regression to detect "
        f"{i['min_regression']:.1%}",
        f"  canary weight {i['weight']:.1%}, online-eval sampling {i['eval_sample_rate']:.1%}",
        "",
        f"  scored samples needed per arm ....... {p['scored_samples_needed_per_arm']:,}",
        f"  candidate-arm requests needed ....... {p['candidate_requests_needed']:,}",
        f"  total route requests needed ......... {p['total_route_requests_needed']:,}",
        "",
        "  when each trigger can start to act (total route requests):",
        f"    error rate / latency .............. "
        f"{p['route_requests_until_error_and_latency_triggers_can_act']:,}",
        f"    heuristic quality (large gaps) .... "
        f"{p['route_requests_until_guard_quality_trigger_can_act']:,}",
        f"    quality at your regression size ... {p['total_route_requests_needed']:,}",
    ]
    d = p["days"]
    if d:
        lines += [
            "",
            f"  at {i['requests_per_day']:,.0f} requests/day (minimum duration "
            f"{p['min_duration_hours']:.0f} h):",
            f"    error / latency triggers ........ {d['until_error_and_latency_triggers_can_act']} days",
            f"    quality trigger (large gaps) .... {d['until_guard_quality_trigger_can_act']} days",
            f"    detect your regression size ..... {d['to_detect_min_regression']} days",
        ]
    for w in p["warnings"]:
        lines.append(f"\n  ! {w}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    a = argparse.ArgumentParser(prog="python -m evals.canary_plan", description=__doc__.split("\n\n")[0])
    a.add_argument(
        "--baseline-bad-rate", type=float, required=True, help="current bad rate on this route, 0-1"
    )
    a.add_argument(
        "--min-regression", type=float, required=True, help="smallest bad-rate increase to detect, 0-1"
    )
    a.add_argument("--weight", type=float, default=0.05, help="canary traffic share (default 0.05)")
    a.add_argument(
        "--eval-sample-rate", type=float, default=0.02, help="EVAL_BASE_SAMPLE_RATE (default 0.02)"
    )
    a.add_argument("--requests-per-day", type=float, default=None)
    a.add_argument("--json", action="store_true")
    return a


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not (0.0 <= args.baseline_bad_rate < 1.0 and 0.0 < args.min_regression < 1.0):
        print("error: --baseline-bad-rate must be in [0, 1) and --min-regression in (0, 1)", file=sys.stderr)
        return 2
    if not (0.0 < args.weight <= 1.0 and 0.0 < args.eval_sample_rate <= 1.0):
        print("error: --weight and --eval-sample-rate must be in (0, 1]", file=sys.stderr)
        return 2
    if args.requests_per_day is not None and args.requests_per_day <= 0:
        print("error: --requests-per-day must be positive", file=sys.stderr)
        return 2
    p = plan(
        baseline_bad_rate=args.baseline_bad_rate,
        min_regression=args.min_regression,
        weight=args.weight,
        eval_sample_rate=args.eval_sample_rate,
        requests_per_day=args.requests_per_day,
    )
    print(json.dumps(p, indent=2) if args.json else render(p))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
