"""
python -m evals.calibrate validate --labels labels.jsonl
python -m evals.calibrate run --labels labels.jsonl [options]

Measures how well the DEPLOYED LLM judge agrees with human labels you supply, so judge
scores can be trusted (or not) as a quality signal (Phase 11c-2, decisions F7/F8).

LABELS FILE (JSONL, one object per line):
  {"id": "a1", "prompt": "...", "response": "...", "human": "good"|"bad"|1..5,
   "provider": "openai"?, "category": "..."?}
You curate this file, by hand and redacted: the gateway never captures content for it. A numeric
human rating of 1-2 counts as bad, 4-5 as good; 3 is ambiguous and is left out of the agreement
numbers (it still feeds the rank correlation).

WHAT IT DOES. Each item is scored with the production rubric (it imports `build_prompt` and
`parse_score` from app.quality.judge, so it cannot drift), through your running gateway as the
judge team, `--repeats` times, after the same PII redaction and length cap the gateway applies.
It then reports sensitivity and specificity with Wilson intervals, Cohen's kappa with a seeded
bootstrap interval, a cutoff sweep, repeat consistency, a length-bias check and a same-provider
split, and PROPOSES a verdict. It refuses a verdict below 30 labelled examples per class.

`--record` sends only the aggregates (a 2x2 table, kappa interval, judge model, rubric hash) to
PUT /admin/evals/calibration. `--save-scores` / `--scores` let you re-analyse without re-spending
judge budget; the scores file holds ids and numbers, no content.

Exit codes: 0 report produced, 1 no verdict possible (too few labels / judge failures),
2 usage / input / connectivity error.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
from pathlib import Path

import httpx

from app.core.policy import redact_pii
from app.quality.calibration import (
    JUDGE_BAD_CUTOFF,
    MIN_PER_CLASS,
    TREND_KAPPA_LO,
    USABLE_KAPPA_LO,
    USABLE_RATE_LO,
    verdict_from,
)
from app.quality.judge import RUBRIC_HASH, JudgeError, LLMJudge
from app.quality.scorers import Sample
from app.quality.stats import bootstrap_kappa, confusion, kappa, spearman, wilson

SWEEP_CUTOFFS = (0.0, 0.25, 0.5, 0.75)
LENGTH_BIAS_RHO = 0.3
MAX_CHARS = 4000  # EVAL_MAX_CONTENT_CHARS default; production caps content the same way


class LabelError(Exception):
    pass


# -- input ---------------------------------------------------------------------------------


def load_labels(path: Path) -> list[dict]:
    items: list[dict] = []
    seen: set[str] = set()
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError as exc:
            raise LabelError(f"{path.name}:{n}: not valid JSON ({exc})") from None
        for key in ("id", "prompt", "response", "human"):
            if key not in obj:
                raise LabelError(f"{path.name}:{n}: missing '{key}'")
        if (
            not isinstance(obj["prompt"], str)
            or not isinstance(obj["response"], str)
            or not obj["response"].strip()
        ):
            raise LabelError(f"{path.name}:{n}: prompt and response must be non-empty strings")
        if obj["id"] in seen:
            raise LabelError(f"{path.name}:{n}: duplicate id {obj['id']!r}")
        seen.add(obj["id"])
        human = obj["human"]
        rating: int | None = None
        if isinstance(human, bool):
            raise LabelError(f"{path.name}:{n}: 'human' must be good|bad or 1-5")
        if isinstance(human, int) and 1 <= human <= 5:
            rating = human
            bad = True if human <= 2 else False if human >= 4 else None
        elif human in ("good", "bad"):
            bad = human == "bad"
        else:
            raise LabelError(f"{path.name}:{n}: 'human' must be good|bad or 1-5, got {human!r}")
        items.append(
            {
                "id": str(obj["id"]),
                "prompt": obj["prompt"],
                "response": obj["response"],
                "human_bad": bad,
                "human_rating": rating,
                "provider": obj.get("provider"),
                "category": obj.get("category"),
            }
        )
    if not items:
        raise LabelError(f"{path.name}: no labelled items")
    return items


def class_counts(items: list[dict]) -> dict[str, int]:
    return {
        "bad": sum(i["human_bad"] is True for i in items),
        "good": sum(i["human_bad"] is False for i in items),
        "ambiguous": sum(i["human_bad"] is None for i in items),
    }


# -- scoring through the gateway -------------------------------------------------------------


def to_sample(item: dict) -> Sample:
    return Sample(
        response_id=item["id"],
        team_id="calibration",
        route="calibration",
        provider=item["provider"] or "unknown",
        model="unknown",
        system=None,
        messages=(("user", redact_pii(item["prompt"])[:MAX_CHARS]),),
        response_text=redact_pii(item["response"])[:MAX_CHARS],
        finish_reason="stop",
        json_expected=False,
        max_tokens=1024,
        reasons=("calibration",),
    )


async def score_items(judge, items: list[dict], *, repeats: int, concurrency: int = 4) -> tuple[dict, dict]:
    """-> ({id: [scores]}, {error_reason: count}). Never raises on a single failed call."""
    sem = asyncio.Semaphore(concurrency)
    scores: dict[str, list[float]] = {i["id"]: [] for i in items}
    errors: dict[str, int] = {}

    async def one(item: dict) -> None:
        async with sem:
            try:
                value = await judge.score(to_sample(item))
            except JudgeError as exc:
                errors[exc.reason] = errors.get(exc.reason, 0) + 1
                return
        if value is not None:
            scores[item["id"]].append(value)

    await asyncio.gather(*(one(i) for i in items for _ in range(repeats)))
    return scores, errors


def save_scores(path: Path, scores: dict[str, list[float]]) -> None:
    path.write_text("".join(json.dumps({"id": k, "scores": v}) + "\n" for k, v in scores.items()))


def load_scores(path: Path) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {}
    for line in path.read_text().splitlines():
        if line.strip():
            obj = json.loads(line)
            out[obj["id"]] = [float(x) for x in obj["scores"]]
    return out


# -- analysis (pure) -----------------------------------------------------------------------


def _rate(k: int, n: int) -> dict:
    lo, hi = wilson(k, n)
    return {"value": (k / n) if n else None, "lo": lo, "hi": hi, "n": n}


def analyze(
    items: list[dict], scores: dict[str, list[float]], *, judge_family: str | None = None, seed: int = 1
) -> dict:
    scored = [i for i in items if scores.get(i["id"])]
    for i in scored:
        i["judge"] = statistics.median(scores[i["id"]])
    report: dict = {
        "n_items": len(items),
        "n_scored": len(scored),
        "n_unscored": len(items) - len(scored),
        "classes": class_counts(scored),
        "rubric_hash": RUBRIC_HASH,
        "cutoff": JUDGE_BAD_CUTOFF,
    }
    binary = [i for i in scored if i["human_bad"] is not None]
    hb = [bool(i["human_bad"]) for i in binary]
    jb = [i["judge"] <= JUDGE_BAD_CUTOFF for i in binary]
    tp, fn, fp, tn = confusion(hb, jb)
    report["confusion"] = {"tp": tp, "fn": fn, "fp": fp, "tn": tn}
    report["sensitivity"] = _rate(tp, tp + fn)  # P(judge says bad | human says bad)
    report["specificity"] = _rate(tn, tn + fp)  # P(judge says good | human says good)
    k = kappa(tp, fn, fp, tn)
    ci = bootstrap_kappa(hb, jb, seed=seed) if binary else None
    report["kappa"] = {"value": k, "lo": ci[0] if ci else None, "hi": ci[1] if ci else None}

    sweep = []
    for c in SWEEP_CUTOFFS:
        t = confusion(hb, [i["judge"] <= c for i in binary])
        sweep.append(
            {
                "cutoff": c,
                "sensitivity": t[0] / (t[0] + t[1]) if t[0] + t[1] else None,
                "specificity": t[3] / (t[2] + t[3]) if t[2] + t[3] else None,
                "kappa": kappa(*t),
            }
        )
    report["sweep"] = sweep

    rated = [i for i in scored if i["human_rating"] is not None]
    report["spearman_rating_vs_judge"] = (
        spearman([i["human_rating"] for i in rated], [i["judge"] for i in rated]) if rated else None
    )

    multi = [i for i in scored if len(scores[i["id"]]) >= 2]
    same = sum(len({s <= JUDGE_BAD_CUTOFF for s in scores[i["id"]]}) == 1 for i in multi)
    report["repeat_consistency"] = {
        "items_with_repeats": len(multi),
        "same_class_share": (same / len(multi)) if multi else None,
        "mean_range": statistics.fmean(max(scores[i["id"]]) - min(scores[i["id"]]) for i in multi)
        if multi
        else None,
    }

    bias = {}
    for label, want in (("bad", True), ("good", False)):
        grp = [i for i in binary if i["human_bad"] is want]
        rho = (
            spearman([len(i["response"]) for i in grp], [i["judge"] for i in grp]) if len(grp) >= 10 else None
        )
        bias[label] = {"n": len(grp), "rho": rho, "flag": rho is not None and abs(rho) >= LENGTH_BIAS_RHO}
    report["length_bias"] = bias

    if judge_family and any(i["provider"] for i in binary):
        groups = {"same_provider": [], "other_provider": []}
        for i in binary:
            if not i["provider"]:
                continue
            groups["same_provider" if i["provider"] == judge_family else "other_provider"].append(
                (i["judge"] <= JUDGE_BAD_CUTOFF) == i["human_bad"]
            )
        report["provider_split"] = {g: _rate(sum(v), len(v)) for g, v in groups.items()}
    else:
        report["provider_split"] = None

    bad_n, good_n = tp + fn, fp + tn
    report["verdict"] = verdict_from(tp, fn, fp, tn, ci[0] if ci else None)
    if report["verdict"] is None:
        report["verdict_blocked_because"] = (
            f"need at least {MIN_PER_CLASS} labelled examples in each class, scored successfully; "
            f"have {bad_n} bad and {good_n} good"
            if min(bad_n, good_n) < MIN_PER_CLASS
            else "kappa could not be estimated"
        )
    return report


# -- output ----------------------------------------------------------------------------------


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x * 100:.1f}%"


def _num(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.2f}"


def render(r: dict, *, judge_model: str) -> str:
    c = r["confusion"]
    lines = [
        f"Judge calibration  (judge model: {judge_model}, rubric {r['rubric_hash']}, 'bad' = judge score <= {r['cutoff']})",  # noqa: E501
        f"items {r['n_items']}, scored {r['n_scored']}, unscored {r['n_unscored']}; "
        f"human classes: {r['classes']['bad']} bad / {r['classes']['good']} good / {r['classes']['ambiguous']} ambiguous",  # noqa: E501
        "",
        "                 judge bad   judge good",
        f"  human bad     {c['tp']:>9}   {c['fn']:>10}",
        f"  human good    {c['fp']:>9}   {c['tn']:>10}",
        "",
    ]
    for name in ("sensitivity", "specificity"):
        v = r[name]
        lines.append(
            f"{name:<12} {_pct(v['value'])}  (95% CI {_pct(v['lo'])} to {_pct(v['hi'])}, n={v['n']})"
        )
    kk = r["kappa"]
    lines.append(
        f"{'kappa':<12} {_num(kk['value'])}  (95% bootstrap CI {_num(kk['lo'])} to {_num(kk['hi'])})"
    )
    if r["spearman_rating_vs_judge"] is not None:
        lines.append(
            f"{'spearman':<12} {_num(r['spearman_rating_vs_judge'])}  (human 1-5 rating vs judge score)"
        )
    lines += ["", "cutoff sweep (judge bad if score <= cutoff):"]
    for s in r["sweep"]:
        lines.append(
            f"  <= {s['cutoff']:<5} sensitivity {_pct(s['sensitivity']):>7}  specificity {_pct(s['specificity']):>7}  kappa {_num(s['kappa'])}"  # noqa: E501
        )
    rc = r["repeat_consistency"]
    lines += [
        "",
        f"repeat consistency: {_pct(rc['same_class_share'])} of {rc['items_with_repeats']} items got the same "  # noqa: E501
        f"good/bad class on every repeat; mean score range {_num(rc['mean_range'])}",
    ]
    for label, b in r["length_bias"].items():
        flag = "  <-- length may be driving the score" if b["flag"] else ""
        lines.append(f"length vs judge score among human-{label}: rho {_num(b['rho'])} (n={b['n']}){flag}")
    ps = r["provider_split"]
    if ps:
        lines.append(
            "agreement with humans: "
            + "; ".join(f"{g} {_pct(v['value'])} (n={v['n']})" for g, v in ps.items())
            + "   (a judge that favours its own provider's answers shows up as a gap)"
        )
    lines.append("")
    if r["verdict"] is None:
        lines.append(f"VERDICT: none. {r['verdict_blocked_because']}.")
    else:
        lines.append(f"PROPOSED VERDICT: {r['verdict']}")
        lines.append(
            f"  usable: kappa lower bound >= {USABLE_KAPPA_LO} and sensitivity/specificity lower bounds >= {USABLE_RATE_LO};"  # noqa: E501
            f" trend_only: kappa lower bound >= {TREND_KAPPA_LO}; else not_usable."
        )
        lines.append(
            "  These cut-offs are a proposal, not a standard: tune them for how you will use the scores."
        )
    return "\n".join(lines)


def record_payload(r: dict, *, judge_model: str, label_source: str | None) -> dict:
    c = r["confusion"]
    return {
        "judge_model": judge_model,
        "rubric_hash": r["rubric_hash"],
        "cutoff": r["cutoff"],
        **c,
        "kappa": r["kappa"]["value"],
        "kappa_lo": r["kappa"]["lo"],
        "kappa_hi": r["kappa"]["hi"],
        "label_source": label_source,
    }


# -- CLI -------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m evals.calibrate", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    v = sub.add_parser("validate", help="check the labels file; no network")
    v.add_argument("--labels", required=True)
    r = sub.add_parser("run", help="score the labels with the judge and report agreement")
    r.add_argument("--labels", required=True)
    r.add_argument("--base-url", default=os.environ.get("GATEWAY_BASE_URL", "http://localhost:8000"))
    r.add_argument("--api-key", default=os.environ.get("EVAL_JUDGE_API_KEY", ""), help="the judge team's key")
    r.add_argument("--judge-model", default=os.environ.get("EVAL_JUDGE_MODEL", "tier-2-fast"))
    r.add_argument("--repeats", type=int, default=3)
    r.add_argument("--seed", type=int, default=1)
    r.add_argument("--scores", help="analyse this saved scores file instead of calling the judge")
    r.add_argument("--save-scores", help="write the raw scores (ids and numbers only) here")
    r.add_argument("--record", action="store_true", help="PUT the aggregates to /admin/evals/calibration")
    r.add_argument("--admin-key", default=os.environ.get("GATEWAY_ADMIN_KEY", ""))
    r.add_argument(
        "--label-source", help="short free text stored with the record, e.g. 'hand-labelled 2026-12'"
    )
    r.add_argument("--json", action="store_true", help="print the report as JSON")
    return p


async def _run(args) -> int:
    items = load_labels(Path(args.labels))
    family = args.judge_model.split(":", 1)[0] if ":" in args.judge_model else None
    if args.scores:
        scores, errors = load_scores(Path(args.scores)), {}
    else:
        if not args.api_key:
            print(
                "error: the judge team's API key is required (--api-key or EVAL_JUDGE_API_KEY)",
                file=sys.stderr,
            )
            return 2
        async with httpx.AsyncClient(base_url=args.base_url) as client:
            judge = LLMJudge(client=client, api_key=args.api_key, model=args.judge_model)
            try:
                scores, errors = await score_items(judge, items, repeats=args.repeats)
            except httpx.HTTPError as exc:  # pragma: no cover - judge maps these itself
                print(f"error: {exc}", file=sys.stderr)
                return 2
        if args.save_scores:
            save_scores(Path(args.save_scores), scores)
    report = analyze(items, scores, judge_family=family, seed=args.seed)
    report["judge_errors"] = errors
    print(json.dumps(report, indent=2) if args.json else render(report, judge_model=args.judge_model))
    if errors:
        print(
            f"\nnote: judge calls failed: {errors} (budget / rate limit / unavailable); those repeats are missing",  # noqa: E501
            file=sys.stderr,
        )
    if report["verdict"] is None:
        return 1
    if args.record:
        if not args.admin_key:
            print("error: --record needs the admin key (--admin-key or GATEWAY_ADMIN_KEY)", file=sys.stderr)
            return 2
        async with httpx.AsyncClient(base_url=args.base_url) as client:
            resp = await client.put(
                "/admin/evals/calibration",
                json=record_payload(report, judge_model=args.judge_model, label_source=args.label_source),
                headers={"X-Gateway-Admin-Key": args.admin_key},
                timeout=30.0,
            )
        if resp.status_code != 200:
            print(
                f"error: gateway refused the record: HTTP {resp.status_code} {resp.text[:300]}",
                file=sys.stderr,
            )
            return 2
        print(f"\nrecorded: status={resp.json()['status']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "validate":
            items = load_labels(Path(args.labels))
            c = class_counts(items)
            print(f"ok: {len(items)} items ({c['bad']} bad, {c['good']} good, {c['ambiguous']} ambiguous)")
            if min(c["bad"], c["good"]) < MIN_PER_CLASS:
                print(f"warning: fewer than {MIN_PER_CLASS} in a class; a verdict will be refused")
            return 0
        return asyncio.run(_run(args))
    except (LabelError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
