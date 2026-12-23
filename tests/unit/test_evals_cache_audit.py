"""Phase 11c-2: python -m evals.cache_audit. Similarities are injected, so no embedding model is needed."""

from __future__ import annotations

import json
import random
from collections import Counter
from pathlib import Path

import pytest

from evals import cache_audit as ca

SEED = Path(__file__).resolve().parents[2] / "evals" / "data" / "cache_pairs_seed.jsonl"


def pairs_and_sims(
    n_same=60, n_diff=60, *, same_lo=0.95, diff_hi=0.97, seed=1, categories=("negation", "entity_swap")
):
    rng = random.Random(seed)
    pairs, sims = [], []
    for i in range(n_same):
        pairs.append({"id": f"s{i}", "a": "a", "b": "b", "same": True, "category": "paraphrase"})
        sims.append(same_lo + (1 - same_lo) * rng.random())
    for i in range(n_diff):
        pairs.append(
            {"id": f"d{i}", "a": "a", "b": "b", "same": False, "category": categories[i % len(categories)]}
        )
        sims.append(0.80 + (diff_hi - 0.80) * rng.random())
    return pairs, sims


# -- seed set -------------------------------------------------------------------------------------


def test_seed_set_is_30_paraphrases_and_30_hard_negatives_in_four_categories():
    pairs = ca.load_pairs(SEED)
    assert Counter(p["same"] for p in pairs) == {True: 30, False: 30}
    cats = Counter(p["category"] for p in pairs if not p["same"])
    assert (
        set(cats) == {"negation", "entity_swap", "number_change", "scope_change"} and min(cats.values()) >= 7
    )
    assert len({p["id"] for p in pairs}) == 60
    for p in pairs:  # a pair of identical strings would be a trivially "same" pair
        assert p["a"] != p["b"]


# -- loading --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("row", "msg"),
    [
        ({"id": "x", "a": "p", "b": "q", "same": "yes"}, "'same' must be true or false"),
        ({"id": "x", "a": "p", "same": True}, "missing 'b'"),
        ({"id": "x", "a": " ", "b": "q", "same": True}, "non-empty"),
    ],
)
def test_bad_pair_rows_are_rejected_with_a_line_number(tmp_path, row, msg):
    f = tmp_path / "p.jsonl"
    f.write_text(json.dumps(row) + "\n")
    with pytest.raises(ca.PairError, match=rf"p.jsonl:1: .*{msg}"):
        ca.load_pairs(f)


def test_duplicate_ids_and_empty_files_are_rejected(tmp_path):
    f = tmp_path / "p.jsonl"
    row = json.dumps({"id": "x", "a": "p", "b": "q", "same": True})
    f.write_text(f"{row}\n{row}\n")
    with pytest.raises(ca.PairError, match="duplicate id"):
        ca.load_pairs(f)
    f.write_text("")
    with pytest.raises(ca.PairError, match="no pairs"):
        ca.load_pairs(f)


# -- scale -----------------------------------------------------------------------------------------


def test_redis_scale_maps_cosine_to_zero_one_and_cosine_scale_is_raw():
    assert ca.to_scale(1.0, "redis") == 1.0 and ca.to_scale(-1.0, "redis") == 0.0
    assert ca.to_scale(0.6, "redis") == pytest.approx(0.8) and ca.to_scale(0.6, "cosine") == 0.6
    assert ca.cosine([1, 0], [0.6, 0.8]) == pytest.approx(0.6)
    assert ca.cosine([0, 0], [1, 1]) == 0.0


async def test_hash_embedder_is_deterministic_and_identical_text_is_maximally_similar():
    e = ca.HashEmbedder()
    a, b = await e.embed("Reset my password"), await e.embed("Reset my password")
    assert a == b and ca.cosine(a, b) == pytest.approx(1.0)
    c = await e.embed("completely unrelated words here")
    assert ca.cosine(a, c) < 0.5


# -- the maths -------------------------------------------------------------------------------------


def test_weighted_precision_formula_and_edge_cases():
    # TPR .9, FPR .01, 10% duplicates: .09 / (.09 + .009) = 0.909...
    assert ca.weighted_precision(0.9, 0.01, 0.1) == pytest.approx(0.0909 / 0.0999, rel=1e-3)
    assert ca.weighted_precision(0.9, 0.0, 0.1) == 1.0
    assert ca.weighted_precision(0.0, 0.0, 0.1) is None
    # the same classifier is worse when real duplicates are rarer
    assert ca.weighted_precision(0.9, 0.05, 0.02) < ca.weighted_precision(0.9, 0.05, 0.5)


def test_the_proposed_threshold_is_the_lowest_meeting_the_target_and_the_sweep_is_monotone():
    pairs, sims = pairs_and_sims(diff_hi=0.97)
    r = ca.analyze(pairs, sims, target_precision=0.99, duplicate_rate=0.1)
    rows = r["rows"]
    assert [x["recall"] for x in rows] == sorted(
        (x["recall"] for x in rows), reverse=True
    )  # recall only falls
    assert [x["fp"] for x in rows] == sorted((x["fp"] for x in rows), reverse=True)
    prop = r["proposed"]
    assert prop is not None and prop["precision_at_duplicate_rate"] >= 0.99
    below = [x for x in rows if x["threshold"] < prop["threshold"]]
    assert all((x["precision_at_duplicate_rate"] or 0) < 0.99 for x in below)
    assert prop["fp"] == 0  # separated classes: the first safe threshold has no wrong hits


def test_a_false_positive_floor_that_cannot_be_separated_gives_no_proposal():
    pairs, sims = pairs_and_sims(diff_hi=1.0, same_lo=0.9)  # hard negatives reach 1.0
    sims = [min(s, 0.999) for s in sims]
    sims[60] = 0.9995  # a hard negative above every grid point
    r = ca.analyze(pairs, sims, target_precision=0.999, duplicate_rate=0.1, grid=(0.9, 0.95, 0.99))
    assert r["proposed"] is None and any("no threshold" in w for w in r["warnings"])


def test_evidence_is_weak_with_few_negatives_and_the_report_says_how_many_it_would_take():
    pairs, sims = pairs_and_sims(n_diff=29)
    r = ca.analyze(pairs, sims, target_precision=0.99, duplicate_rate=0.1)
    assert r["evidence"] == "weak"
    needed = r["negatives_needed_for_target"]
    fpr_max = r["proposed"]["recall"] * 0.1 * 0.01 / (0.99 * 0.9)
    assert needed is not None
    assert ca.wilson(0, needed - 1)[1] > fpr_max
    assert ca.wilson(0, needed)[1] <= fpr_max
    assert any("only 29 different-answer pairs" in w for w in r["warnings"])
    assert "evidence: weak" in ca.render(r, embedder="fastembed", scale="redis")


def test_evidence_is_supported_when_the_negative_set_is_large_enough():
    pairs, sims = pairs_and_sims(n_same=300, n_diff=4000, diff_hi=0.90, same_lo=0.97)
    r = ca.analyze(pairs, sims, target_precision=0.99, duplicate_rate=0.1)
    assert r["evidence"] == "supported"


def test_it_warns_when_the_configured_threshold_is_below_the_proposal_and_not_when_above():
    pairs, sims = pairs_and_sims(diff_hi=0.985, same_lo=0.97)
    low = ca.analyze(pairs, sims, current_threshold=0.90)
    assert any("BELOW the proposed" in w for w in low["warnings"])
    high = ca.analyze(pairs, sims, current_threshold=0.995)
    assert not any("BELOW the proposed" in w for w in high["warnings"])


def test_the_duplicate_rate_assumption_moves_the_proposal():
    """One look-alike negative at 0.96 among 100: harmless if half of traffic is duplicates (1% FPR vs
    a 50% base rate), not acceptable if only 10% is."""
    rng = random.Random(4)
    pairs, sims = [], []
    for i in range(60):
        pairs.append({"id": f"s{i}", "a": "a", "b": "b", "same": True, "category": "paraphrase"})
        sims.append(0.97 + 0.03 * rng.random())
    for i in range(100):
        pairs.append({"id": f"d{i}", "a": "a", "b": "b", "same": False, "category": "negation"})
        sims.append(0.96 if i == 0 else 0.5)
    common = ca.analyze(pairs, sims, target_precision=0.99, duplicate_rate=0.5)["proposed"]
    rare = ca.analyze(pairs, sims, target_precision=0.99, duplicate_rate=0.1)["proposed"]
    assert common["threshold"] == 0.8 and common["fp"] == 1
    assert rare["threshold"] == 0.965 and rare["fp"] == 0


def test_wrong_answer_hits_are_broken_down_by_category_at_the_proposed_threshold():
    pairs, sims = pairs_and_sims(diff_hi=0.97, categories=("negation", "number_change"))
    sims[60] = 0.9999  # the first negation pair is a near-identical look-alike
    r = ca.analyze(pairs, sims, target_precision=0.5, duplicate_rate=0.5)
    cats = r["false_positives_by_category_at_proposed"]
    assert set(cats) == {"negation", "number_change"} and all(v["fp"] <= v["n"] for v in cats.values())
    assert cats["negation"]["fp"] >= 1  # the 0.9999 look-alike clears every threshold in the sweep
    assert sum(v["fp"] for v in cats.values()) == r["proposed"]["fp"]


def test_a_set_without_negatives_or_positives_does_not_crash_or_propose():
    pos_only = [{"id": "a", "a": "x", "b": "y", "same": True, "category": "paraphrase"}]
    r = ca.analyze(pos_only, [0.99])
    assert r["proposed"] is None
    neg_only = [{"id": "a", "a": "x", "b": "y", "same": False, "category": "other"}]
    assert ca.analyze(neg_only, [0.99])["proposed"] is None


# -- CLI --------------------------------------------------------------------------------------------


def test_cli_runs_on_the_seed_set_with_the_hash_embedder_and_labels_it_a_stand_in(capsys):
    rc = ca.main(["--pairs", str(SEED), "--embedder", "hash"])
    out = capsys.readouterr().out
    assert rc in (0, 1) and "60 pairs: 30 same-answer, 30 different-answer" in out
    assert "test stand-in with no semantics" in out


def test_cli_json_and_argument_errors(tmp_path, capsys):
    assert ca.main(["--pairs", str(SEED), "--embedder", "hash", "--json"]) in (0, 1)
    assert json.loads(capsys.readouterr().out)["n_pairs"] == 60
    assert ca.main(["--pairs", str(tmp_path / "missing.jsonl"), "--embedder", "hash"]) == 2
    assert ca.main(["--pairs", str(SEED), "--embedder", "hash", "--duplicate-rate", "1.5"]) == 2
    assert ca.main(["--pairs", str(SEED), "--embedder", "hash", "--target-precision", "0"]) == 2


def test_cli_takes_the_current_threshold_from_the_environment_default(monkeypatch):
    monkeypatch.setenv("CACHE_SIMILARITY_THRESHOLD", "0.91")
    assert ca.build_parser().parse_args(["--pairs", "x"]).current_threshold == 0.91
