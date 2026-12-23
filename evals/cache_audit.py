"""
python -m evals.cache_audit --pairs pairs.jsonl [options]

Chooses a semantic-cache similarity threshold from labelled prompt pairs (Phase 11c-2, F6b).

PAIRS FILE (JSONL): {"id": "p1", "a": "prompt one", "b": "prompt two", "same": true|false,
                    "category": "paraphrase"|"negation"|"entity_swap"|"number_change"|"scope_change"|...}
`same: true` means a cached answer to `a` is a correct answer to `b`. `same: false` pairs are
the dangerous ones: prompts that look alike but need a different answer (hard negatives).

The gateway serves a cached answer when similarity >= CACHE_SIMILARITY_THRESHOLD, so a false
positive here is a WRONG ANSWER served from cache. This tool embeds each pair with the gateway's
own embedder, sweeps thresholds and reports, per threshold: precision, recall (the hit rate you
keep) and false-positive rate, with Wilson intervals. It proposes the lowest threshold whose
precision meets `--target-precision` at your assumed duplicate rate, labels it "supported" only if
the WORST-CASE precision (upper confidence bound on the false-positive rate) also meets the target,
and warns when the configured threshold is lower. Be aware how demanding that is: at a 10%
duplicate rate a 99% precision target needs a false-positive rate near 0.1%, and zero false
positives among N different-answer pairs: the report uses the Wilson 95% upper bound.
The report prints how many different-answer pairs it would take to support your target.

SIMILARITY SCALE. The gateway compares Redis's VSIM score to the threshold. `--scale redis`
(default) maps cosine to (1 + cos) / 2, which is how the Redis vector-set reply is scaled
(0 = opposite, 1 = identical); `--scale cosine` leaves raw cosine. tests/integration/
test_cache_real_redis.py checks the scale against a real Redis 8, in CI.

DUPLICATE RATE. Precision depends on how often real traffic has a same-answer neighbour, not on
the ratio in your pairs file. `--duplicate-rate d` re-weights: precision = TPR*d / (TPR*d +
FPR*(1-d)). The default (0.1) is an assumption: set it from your own traffic.

LIMITS. A threshold chosen on a few dozen pairs is a starting point. The seed set
(evals/data/cache_pairs_seed.jsonl) is synthetic and general-purpose: it shows the tool and is NOT
a substitute for pairs from your domain. `--embedder hash` is a deterministic offline stand-in for
demos and tests; its similarities are NOT the real model's, so never pick a production threshold
from it.

Exit codes: 0 report produced, 1 no threshold meets the target, 2 usage / input error.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import sys
from pathlib import Path

from app.quality.stats import wilson

DEFAULT_GRID = tuple(round(0.80 + 0.005 * i, 3) for i in range(0, 40))  # 0.80 .. 0.995
CURRENT_DEFAULT_THRESHOLD = 0.97


class PairError(Exception):
    pass


def load_pairs(path: Path) -> list[dict]:
    pairs, seen = [], set()
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError as exc:
            raise PairError(f"{path.name}:{n}: not valid JSON ({exc})") from None
        for key in ("id", "a", "b", "same"):
            if key not in obj:
                raise PairError(f"{path.name}:{n}: missing '{key}'")
        if not isinstance(obj["same"], bool):
            raise PairError(f"{path.name}:{n}: 'same' must be true or false")
        if not (
            isinstance(obj["a"], str) and isinstance(obj["b"], str) and obj["a"].strip() and obj["b"].strip()
        ):
            raise PairError(f"{path.name}:{n}: 'a' and 'b' must be non-empty strings")
        if obj["id"] in seen:
            raise PairError(f"{path.name}:{n}: duplicate id {obj['id']!r}")
        seen.add(obj["id"])
        pairs.append(
            {
                "id": str(obj["id"]),
                "a": obj["a"],
                "b": obj["b"],
                "same": obj["same"],
                "category": obj.get("category") or ("paraphrase" if obj["same"] else "other"),
            }
        )
    if not pairs:
        raise PairError(f"{path.name}: no pairs")
    return pairs


# -- embedders -------------------------------------------------------------------------------


class HashEmbedder:
    """Deterministic bag-of-words hashing embedder. Offline demo/test stand-in ONLY."""

    dimension = 256

    async def embed(self, text: str) -> list[float]:
        vec = [0.0] * self.dimension
        for tok in text.lower().replace("?", " ").replace(",", " ").replace(".", " ").split():
            h = int(hashlib.sha256(tok.encode()).hexdigest(), 16)
            vec[h % self.dimension] += 1.0 if (h >> 8) & 1 else -1.0
            vec[(h >> 16) % self.dimension] += 0.5
        return vec


def make_embedder(name: str):
    if name == "hash":
        return HashEmbedder()
    from app.caching.embedding import FastEmbedProvider  # the gateway's own embedder

    return FastEmbedProvider()


def cosine(u: list[float], v: list[float]) -> float:
    nu, nv = math.sqrt(sum(x * x for x in u)), math.sqrt(sum(x * x for x in v))
    if nu == 0 or nv == 0:
        return 0.0
    return sum(x * y for x, y in zip(u, v, strict=True)) / (nu * nv)


def to_scale(cos: float, scale: str) -> float:
    return (1.0 + cos) / 2.0 if scale == "redis" else cos


async def similarities(pairs: list[dict], embedder, *, scale: str) -> list[float]:
    out = []
    for p in pairs:
        a, b = await asyncio.gather(embedder.embed(p["a"]), embedder.embed(p["b"]))
        out.append(to_scale(cosine(a, b), scale))
    return out


# -- analysis (pure) -------------------------------------------------------------------------


def weighted_precision(tpr: float, fpr: float, duplicate_rate: float) -> float | None:
    denom = tpr * duplicate_rate + fpr * (1.0 - duplicate_rate)
    return None if denom == 0 else tpr * duplicate_rate / denom


def analyze(
    pairs: list[dict],
    sims: list[float],
    *,
    target_precision: float = 0.99,
    duplicate_rate: float = 0.1,
    current_threshold: float = CURRENT_DEFAULT_THRESHOLD,
    grid: tuple[float, ...] = DEFAULT_GRID,
) -> dict:
    pos = [s for p, s in zip(pairs, sims, strict=True) if p["same"]]
    neg = [(p, s) for p, s in zip(pairs, sims, strict=True) if not p["same"]]
    rows = []
    for t in sorted(set(grid) | {current_threshold}):
        tp = sum(s >= t for s in pos)
        fp = sum(s >= t for _, s in neg)
        tpr, fpr = (tp / len(pos) if pos else None), (fp / len(neg) if neg else None)
        fpr_hi = wilson(fp, len(neg))[1] if neg else None
        row = {
            "threshold": t,
            "tp": tp,
            "fp": fp,
            "recall": tpr,
            "recall_ci": wilson(tp, len(pos)) if pos else None,
            "fpr": fpr,
            "fpr_ci": wilson(fp, len(neg)) if neg else None,
            "precision_in_set": (tp / (tp + fp)) if tp + fp else None,
            "precision_at_duplicate_rate": weighted_precision(tpr, fpr, duplicate_rate)
            if pos and neg
            else None,
            # conservative: assumes the false-positive rate is as bad as the set is consistent with
            "precision_worst_case": (
                weighted_precision(wilson(tp, len(pos))[0], fpr_hi, duplicate_rate) if pos and neg else None
            ),
        }
        rows.append(row)
    ok = [
        r
        for r in rows
        if r["precision_at_duplicate_rate"] is not None
        and r["precision_at_duplicate_rate"] >= target_precision
    ]
    proposed = min(ok, key=lambda r: r["threshold"]) if ok else None
    evidence = None
    if proposed is not None:
        evidence = (
            "supported"
            if proposed["precision_worst_case"] is not None
            and proposed["precision_worst_case"] >= target_precision
            else "weak"
        )
    cur = next(r for r in rows if r["threshold"] == current_threshold)
    by_cat: dict[str, dict] = {}
    if proposed:
        t = proposed["threshold"]
        for p, s in neg:
            c = by_cat.setdefault(p["category"], {"n": 0, "fp": 0})
            c["n"] += 1
            c["fp"] += s >= t
    return {
        "n_pairs": len(pairs),
        "n_same": len(pos),
        "n_different": len(neg),
        "target_precision": target_precision,
        "duplicate_rate": duplicate_rate,
        "current_threshold": current_threshold,
        "current": cur,
        "rows": rows,
        "proposed": proposed,
        "evidence": evidence,
        "negatives_needed_for_target": negatives_needed(
            target_precision, duplicate_rate, recall=proposed["recall"] if proposed else None
        ),
        "false_positives_by_category_at_proposed": by_cat,
        "warnings": _warnings(pos, neg, cur, proposed),
    }


def negatives_needed(target: float, duplicate_rate: float, *, recall: float | None) -> int | None:
    """Different-answer pairs needed before zero false positives would SUPPORT the target
    (Wilson 95% upper bound: 0 of N means FPR is below wilson(0, N)[1]).
    None if recall is unknown or 0."""
    if not recall:
        return None
    fpr_max = recall * duplicate_rate * (1 - target) / (target * (1 - duplicate_rate))
    if fpr_max <= 0:
        return None

    high = 1
    while wilson(0, high)[1] > fpr_max:
        high *= 2
    low = 0
    while low < high:
        mid = (low + high) // 2
        if wilson(0, mid)[1] <= fpr_max:
            high = mid
        else:
            low = mid + 1
    return low


def _warnings(pos, neg, cur, proposed) -> list[str]:
    w = []
    if len(neg) < 30:
        w.append(
            f"only {len(neg)} different-answer pairs; the false-positive rate is poorly pinned down (want 30+)"  # noqa: E501
        )
    if len(pos) < 30:
        w.append(f"only {len(pos)} same-answer pairs; the hit-rate estimate is rough (want 30+)")
    if proposed is None:
        w.append("no threshold in the sweep meets the target precision on this set")
    elif proposed["recall"] is not None and proposed["recall"] < 0.2:
        w.append(
            f"at the proposed threshold only {proposed['recall'] * 100:.0f}% of same-answer pairs hit: the cache would barely help"  # noqa: E501
        )
    elif cur["threshold"] < proposed["threshold"]:
        w.append(
            f"the configured threshold {cur['threshold']} is BELOW the proposed {proposed['threshold']}: "
            "at the assumed duplicate rate it is not shown to meet the target precision on this set"
        )
    return w


def _pct(x) -> str:
    return "n/a" if x is None else f"{x * 100:5.1f}%"


def render(r: dict, *, embedder: str, scale: str) -> str:
    lines = [
        f"Cache threshold audit  (embedder: {embedder}, scale: {scale})",
        f"{r['n_pairs']} pairs: {r['n_same']} same-answer, {r['n_different']} different-answer; "
        f"target precision {_pct(r['target_precision']).strip()} at an assumed duplicate rate of {_pct(r['duplicate_rate']).strip()}",  # noqa: E501
        "",
        "threshold  recall(hit rate)  false-pos rate [95% CI]      precision@dup  worst-case",
    ]
    show = {
        x["threshold"]
        for x in r["rows"]
        if x["threshold"] in (0.8, 0.85, 0.9, 0.92, 0.94, 0.95, 0.96, 0.97, 0.98, 0.99)
    }
    show |= {r["current_threshold"]}
    if r["proposed"]:
        show.add(r["proposed"]["threshold"])
    for row in r["rows"]:
        if row["threshold"] not in show:
            continue
        mark = " <- current" if row["threshold"] == r["current_threshold"] else ""
        mark += " <- proposed" if r["proposed"] and row["threshold"] == r["proposed"]["threshold"] else ""
        lo, hi = row["fpr_ci"] or (None, None)
        lines.append(
            f"  {row['threshold']:<7} {_pct(row['recall']):>9}          {_pct(row['fpr'])} [{_pct(lo).strip()}-{_pct(hi).strip()}]"  # noqa: E501
            f"      {_pct(row['precision_at_duplicate_rate'])}        {_pct(row['precision_worst_case'])}{mark}"  # noqa: E501
        )
    lines.append("")
    if r["proposed"]:
        p, c = r["proposed"], r["current"]
        lines.append(
            f"PROPOSED CACHE_SIMILARITY_THRESHOLD: {p['threshold']}  (lowest meeting the target on this set; "
            f"evidence: {r['evidence']})"
        )
        if r["evidence"] == "weak" and r["negatives_needed_for_target"]:
            lines.append(
                f"  the set cannot rule out a worse false-positive rate; about {r['negatives_needed_for_target']} "  # noqa: E501
                "different-answer pairs with no false positives would support this target"
            )
        if p["recall"] is not None and c["recall"] is not None:
            lines.append(
                f"  hit rate on same-answer pairs: {_pct(p['recall']).strip()} at proposed vs {_pct(c['recall']).strip()} at the current {c['threshold']}"  # noqa: E501
            )
        if r["false_positives_by_category_at_proposed"]:
            parts = [
                f"{k} {v['fp']}/{v['n']}"
                for k, v in sorted(r["false_positives_by_category_at_proposed"].items())
            ]
            lines.append(
                "  wrong-answer hits at the proposed threshold, by pair category: " + ", ".join(parts)
            )
    else:
        lines.append("PROPOSED CACHE_SIMILARITY_THRESHOLD: none")
    for w in r["warnings"]:
        lines.append(f"WARNING: {w}")
    if embedder == "hash":
        lines.append(
            "WARNING: the 'hash' embedder is a test stand-in with no semantics; do not use these numbers."
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m evals.cache_audit", description=__doc__)
    p.add_argument("--pairs", required=True)
    p.add_argument("--embedder", choices=["fastembed", "hash"], default="fastembed")
    p.add_argument("--scale", choices=["redis", "cosine"], default="redis")
    p.add_argument("--target-precision", type=float, default=0.99)
    p.add_argument("--duplicate-rate", type=float, default=0.1)
    p.add_argument(
        "--current-threshold",
        type=float,
        default=float(os.environ.get("CACHE_SIMILARITY_THRESHOLD", CURRENT_DEFAULT_THRESHOLD)),
    )
    p.add_argument("--json", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not (0.0 < args.duplicate_rate < 1.0 and 0.0 < args.target_precision < 1.0):
        print(
            "error: --duplicate-rate and --target-precision must be strictly between 0 and 1", file=sys.stderr
        )
        return 2
    try:
        pairs = load_pairs(Path(args.pairs))
        embedder = make_embedder(args.embedder)
        sims = asyncio.run(similarities(pairs, embedder, scale=args.scale))
    except (PairError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # embedder load / download failures: say so plainly
        print(f"error: embedding failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    report = analyze(
        pairs,
        sims,
        target_precision=args.target_precision,
        duplicate_rate=args.duplicate_rate,
        current_threshold=args.current_threshold,
    )
    print(
        json.dumps(report, indent=2)
        if args.json
        else render(report, embedder=args.embedder, scale=args.scale)
    )
    return 0 if report["proposed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
