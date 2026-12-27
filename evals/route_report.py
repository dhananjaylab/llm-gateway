"""
python -m evals.route_report --redis-url redis://localhost:6379/0 [--json]
python -m evals.route_report --pairs-file pairs.jsonl [--json]

Ranks shadow-mirrored candidates (Phase 12a) per route, as ADVICE. Read-only: it reads the `shadow:pairs`
stream (or a JSONL export of it, one record per line with the stream's field names) and prints, per
(route, candidate), the paired quality verdicts, the paired cost and latency ratios, how many pairs there are
versus how many are needed, and one of four advice classes:

    canary_candidate / no_clear_benefit / insufficient_evidence / do_not_switch

It never says "switch". The strongest outcome is `canary_candidate`, with the `evals.canary_plan` command to
size the canary; promotion stays a human decision and the canary's rollback guard (Phase 12b) is the only
automation. Heuristic scorers only unless judge pairs are present.

Exit codes: 0 report produced (whatever the advice), 2 usage / unreadable input.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from app.routing.compare import DEFAULT_DELTA
from app.routing.ranking import CANARY_CANDIDATE, build_ranking

STREAM_KEY = "shadow:pairs"


def load_jsonl(path: str) -> list[dict]:
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    val = json.loads(line)
                    out.append(val if isinstance(val, dict) else {})
                except ValueError:
                    out.append({})  # counted as malformed
    return out


async def load_redis(url: str, limit: int) -> list[dict]:
    import redis.asyncio as aioredis

    r = aioredis.from_url(url, decode_responses=True)
    try:
        raw = await r.xrevrange(STREAM_KEY, count=limit)
    finally:
        await r.aclose()
    return [f for _id, f in raw]


def render(result: dict) -> str:
    lines = []
    if not result["rows"]:
        lines.append("No shadow pairs found. Is the shadow mirror enabled and a rule set?")
    for r in result["rows"]:
        cost = "n/a" if r["cost_ratio"] is None else f"{r['cost_ratio']:.2f}x"
        lat = "n/a" if r["latency_ratio_median"] is None else f"{r['latency_ratio_median']:.2f}x"
        need = r["pairs_needed"] if r["pairs_needed"] is not None else "n/a"
        lines.append(f"{r['route']}  ->  {r['candidate']}")
        lines.append(f"  advice : {r['advice']}  ({'; '.join(r['reasons'])})")
        lines.append(
            f"  pairs  : {r['n_pairs']} (needed {need}); judge pairs {r['judge_pairs']}; "
            f"cost {cost}; latency {lat}"
        )
        for name, s in sorted(r["report"]["scorers"].items()):
            lines.append(f"  {name:<14} {s['verdict']:<26} diff {s['bad_rate_diff']:+.3f} (n={s['n']})")
        if r["advice"] == CANARY_CANDIDATE:
            lines.append(
                "  next   : size a canary with `python -m evals.canary_plan --baseline-bad-rate <p> "
                "--min-regression 0.05 --requests-per-day <n>`"
            )
        lines.append("")
    if result["malformed_records"]:
        lines.append(f"{result['malformed_records']} malformed record(s) ignored.")
    lines.extend(f"* {c}" for c in result["caveats"])
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    a = argparse.ArgumentParser(prog="python -m evals.route_report", description=__doc__.split("\n\n")[0])
    src = a.add_mutually_exclusive_group(required=True)
    src.add_argument("--redis-url")
    src.add_argument("--pairs-file")
    a.add_argument("--limit", type=int, default=5000, help="newest N stream records (Redis only)")
    a.add_argument("--delta", type=float, default=DEFAULT_DELTA)
    a.add_argument("--json", action="store_true")
    return a


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not 0 < args.delta < 1 or args.limit < 1:
        print("error: --delta must be in (0,1) and --limit >= 1", file=sys.stderr)
        return 2
    try:
        records = (
            load_jsonl(args.pairs_file)
            if args.pairs_file
            else asyncio.run(load_redis(args.redis_url, args.limit))
        )
    except Exception as exc:
        print(f"error: could not read pairs: {exc}", file=sys.stderr)
        return 2
    result = build_ranking(records, delta=args.delta)
    print(json.dumps(result, indent=2, default=str) if args.json else render(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
