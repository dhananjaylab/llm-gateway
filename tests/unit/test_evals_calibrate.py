"""Phase 11c-2: python -m evals.calibrate."""

from __future__ import annotations

import json
import random
from pathlib import Path

import httpx
import pytest
import respx

from app.quality.judge import RUBRIC_HASH, LLMJudge
from evals import calibrate as cal

EXAMPLE = Path(__file__).resolve().parents[2] / "evals" / "data" / "calibration_labels.example.jsonl"


def write_labels(tmp_path: Path, rows: list[dict]) -> Path:
    p = tmp_path / "labels.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return p


def make_items(n_bad=40, n_good=40, *, agree=0.85, seed=5, provider=None):
    """Labelled items plus synthetic judge scores that agree with humans `agree` of the time."""
    rng = random.Random(seed)
    items, scores = [], {}
    for i in range(n_bad + n_good):
        bad = i < n_bad
        judge_bad = bad if rng.random() < agree else not bad
        items.append(
            {
                "id": f"i{i}",
                "prompt": "p",
                "response": "r" * (10 + i),
                "human_bad": bad,
                "human_rating": None,
                "provider": provider,
                "category": None,
            }
        )
        base = 0.0 if judge_bad else 1.0
        scores[f"i{i}"] = [base, base, base]
    return items, scores


# -- labels file -------------------------------------------------------------------------------


def test_the_shipped_example_labels_file_is_valid():
    items = cal.load_labels(EXAMPLE)
    assert len(items) == 6
    assert cal.class_counts(items) == {"bad": 3, "good": 3, "ambiguous": 0}


def test_numeric_ratings_map_to_good_bad_and_ambiguous(tmp_path):
    rows = [{"id": str(r), "prompt": "p", "response": "x", "human": r} for r in (1, 2, 3, 4, 5)]
    items = cal.load_labels(write_labels(tmp_path, rows))
    assert [i["human_bad"] for i in items] == [True, True, None, False, False]
    assert cal.class_counts(items) == {"bad": 2, "good": 2, "ambiguous": 1}


@pytest.mark.parametrize(
    ("row", "msg"),
    [
        ({"id": "a", "prompt": "p", "response": "x", "human": "maybe"}, "good|bad or 1-5"),
        ({"id": "a", "prompt": "p", "response": "x", "human": 6}, "good|bad or 1-5"),
        ({"id": "a", "prompt": "p", "response": "x", "human": True}, "good|bad or 1-5"),
        ({"id": "a", "prompt": "p", "response": "   ", "human": "good"}, "non-empty"),
        ({"id": "a", "prompt": "p", "human": "good"}, "missing 'response'"),
    ],
)
def test_bad_label_rows_are_rejected_with_a_line_number(tmp_path, row, msg):
    with pytest.raises(cal.LabelError, match=rf"labels.jsonl:1: .*{msg}"):
        cal.load_labels(write_labels(tmp_path, [row]))


def test_duplicate_ids_and_empty_files_are_rejected(tmp_path):
    r = {"id": "a", "prompt": "p", "response": "x", "human": "good"}
    with pytest.raises(cal.LabelError, match="duplicate id"):
        cal.load_labels(write_labels(tmp_path, [r, r]))
    with pytest.raises(cal.LabelError, match="no labelled items"):
        cal.load_labels(write_labels(tmp_path, []))


# -- analysis ------------------------------------------------------------------------------------


def test_analysis_reproduces_a_hand_computed_table():
    items, scores = make_items(40, 40, agree=1.0)
    # force exactly 8 judge misses on each side: tp 32 fn 8 / fp 8 tn 32
    for i in range(8):
        scores[f"i{i}"] = [1.0] * 3
        scores[f"i{40 + i}"] = [0.0] * 3
    r = cal.analyze(items, scores)
    assert r["confusion"] == {"tp": 32, "fn": 8, "fp": 8, "tn": 32}
    assert r["sensitivity"]["value"] == pytest.approx(0.8) and r["specificity"]["value"] == pytest.approx(0.8)
    assert r["kappa"]["value"] == pytest.approx(0.6)  # po .8, pe .5
    assert r["kappa"]["lo"] < 0.6 < r["kappa"]["hi"]
    assert r["classes"] == {"bad": 40, "good": 40, "ambiguous": 0}


def test_a_good_judge_gets_a_usable_verdict_and_a_poor_one_does_not():
    items, scores = make_items(50, 50, agree=0.97, seed=2)
    assert cal.analyze(items, scores)["verdict"] == "usable"
    items, scores = make_items(50, 50, agree=0.5, seed=2)
    assert cal.analyze(items, scores)["verdict"] == "not_usable"


def test_no_verdict_below_thirty_per_class_and_it_says_why():
    items, scores = make_items(29, 60, agree=1.0)
    r = cal.analyze(items, scores)
    assert r["verdict"] is None
    assert (
        "need at least 30" in r["verdict_blocked_because"]
        and "29 bad and 60 good" in r["verdict_blocked_because"]
    )
    assert "VERDICT: none" in cal.render(r, judge_model="m")


def test_ambiguous_ratings_and_unscored_items_are_left_out_of_the_agreement_numbers():
    items, scores = make_items(40, 40, agree=1.0)
    items.append({**items[0], "id": "mid", "human_bad": None, "human_rating": 3})
    scores["mid"] = [0.0]
    items.append({**items[0], "id": "unscored", "human_bad": True})
    r = cal.analyze(items, scores)
    assert r["n_unscored"] == 1
    assert sum(r["confusion"].values()) == 80


def test_spearman_is_reported_for_one_to_five_ratings():
    items = [
        {"id": str(k), "human_bad": k <= 2, "human_rating": k, "response": "x", "provider": None}
        for k in (1, 2, 3, 4, 5, 1, 2, 3, 4, 5)
    ]
    scores = {i["id"]: [(i["human_rating"] - 1) / 4] for i in items} | {}
    items = [dict(i, id=f"{i['id']}-{n}") for n, i in enumerate(items)]
    scores = {i["id"]: [(i["human_rating"] - 1) / 4] for i in items}
    assert cal.analyze(items, scores)["spearman_rating_vs_judge"] == pytest.approx(1.0)


def test_repeat_consistency_counts_items_whose_class_flips_between_repeats():
    items, scores = make_items(40, 40, agree=1.0)
    scores["i0"] = [0.0, 1.0, 0.0]  # flips
    r = cal.analyze(items, scores)["repeat_consistency"]
    assert r["items_with_repeats"] == 80 and r["same_class_share"] == pytest.approx(79 / 80)


def test_length_bias_is_flagged_when_the_judge_just_likes_long_answers():
    items, scores = make_items(40, 40, agree=1.0)
    for k, i in enumerate(items):  # within each class, score rises with length
        scores[i["id"]] = [0.25 + (k % 40) * 0.01] * 3
    flagged = cal.analyze(items, scores)["length_bias"]
    assert flagged["bad"]["flag"] and flagged["good"]["flag"]
    items, scores = make_items(40, 40, agree=1.0)
    assert not any(v["flag"] for v in cal.analyze(items, scores)["length_bias"].values())


def test_provider_split_shows_a_self_preference_gap():
    items, scores = make_items(40, 40, agree=1.0)
    for k, i in enumerate(items):
        i["provider"] = "openai" if k % 2 == 0 else "anthropic"
    for i in items[0::2]:  # the judge's own provider: it waves bad answers through
        if i["human_bad"]:
            scores[i["id"]] = [1.0] * 3
    split = cal.analyze(items, scores, judge_family="openai")["provider_split"]
    assert split["same_provider"]["value"] < split["other_provider"]["value"] - 0.2
    assert cal.analyze(items, scores)["provider_split"] is None  # no family known: no split


def test_the_cutoff_sweep_covers_the_documented_cutoffs():
    items, scores = make_items(40, 40, agree=0.9)
    assert [s["cutoff"] for s in cal.analyze(items, scores)["sweep"]] == [0.0, 0.25, 0.5, 0.75]


def test_the_report_is_deterministic():
    items, scores = make_items(40, 40, agree=0.9)
    assert cal.analyze(items, scores, seed=3) == cal.analyze(items, scores, seed=3)


def test_record_payload_is_aggregates_only_and_carries_the_deployed_rubric_hash():
    items, scores = make_items(40, 40, agree=0.95)
    r = cal.analyze(items, scores)
    payload = cal.record_payload(r, judge_model="tier-2-fast", label_source="hand")
    assert set(payload) == {
        "judge_model", "rubric_hash", "cutoff", "tp", "fn", "fp", "tn", "kappa", "kappa_lo", "kappa_hi",
        "label_source",
    }  # fmt: skip
    assert payload["rubric_hash"] == RUBRIC_HASH and payload["cutoff"] == 0.25
    assert "prompt" not in json.dumps(payload) and "response" not in json.dumps(payload)


# -- scoring through the judge ------------------------------------------------------------------


def _judge(client):
    return LLMJudge(client=client, api_key="k", model="openai:gpt-x")


@respx.mock
async def test_scoring_uses_the_production_prompt_redacts_and_repeats():
    route = respx.post("http://gw/v1/chat/completions").mock(
        return_value=httpx.Response(200, json={"choices": [{"message": {"content": '{"score": 5}'}}]})
    )
    items = [{"id": "a", "prompt": "mail me at bob@example.com", "response": "ok " * 3000, "provider": None}]
    async with httpx.AsyncClient(base_url="http://gw") as c:
        scores, errors = await cal.score_items(_judge(c), items, repeats=3)
    assert scores == {"a": [1.0, 1.0, 1.0]} and errors == {}
    assert route.call_count == 3
    sent = json.loads(route.calls[0].request.content)
    prompt = sent["messages"][0]["content"]
    assert "bob@example.com" not in prompt and "<<<CONVERSATION" in prompt  # redacted, production template
    assert len(prompt) < 4000 + 4000 + 1500  # both fields capped
    assert sent["temperature"] == 0
    assert route.calls[0].request.headers["X-Gateway-API-Key"] == "k"


@respx.mock
async def test_failed_judge_calls_are_counted_not_raised():
    respx.post("http://gw/v1/chat/completions").mock(side_effect=[
        httpx.Response(402), httpx.Response(200, json={"choices": [{"message": {"content": "garbage"}}]}),
        httpx.Response(200, json={"choices": [{"message": {"content": '{"score": 1}'}}]}),
    ])  # fmt: skip
    items = [{"id": "a", "prompt": "p", "response": "r", "provider": None}]
    async with httpx.AsyncClient(base_url="http://gw") as c:
        scores, errors = await cal.score_items(_judge(c), items, repeats=3, concurrency=1)
    assert errors == {"budget": 1, "bad_output": 1} and scores == {"a": [0.0]}


def test_saved_scores_hold_ids_and_numbers_only(tmp_path):
    cal.save_scores(tmp_path / "s.jsonl", {"a": [0.0, 0.25], "b": [1.0]})
    text = (tmp_path / "s.jsonl").read_text()
    assert set(json.loads(text.splitlines()[0])) == {"id", "scores"}
    assert cal.load_scores(tmp_path / "s.jsonl") == {"a": [0.0, 0.25], "b": [1.0]}


def record_args(labels, scores):
    return [
        "run", "--labels", str(labels), "--scores", str(scores),
        "--record", "--base-url", "http://gw", "--admin-key", "a",
    ]  # fmt: skip


# -- CLI ------------------------------------------------------------------------------------------


def _files(tmp_path, n_bad=40, n_good=40, agree=0.95):
    items, scores = make_items(n_bad, n_good, agree=agree)
    rows = [
        {
            "id": i["id"],
            "prompt": "p",
            "response": i["response"],
            "human": "bad" if i["human_bad"] else "good",
        }
        for i in items
    ]
    labels = write_labels(tmp_path, rows)
    cal.save_scores(tmp_path / "scores.jsonl", scores)
    return labels, tmp_path / "scores.jsonl"


def test_cli_validate_and_run_from_saved_scores(tmp_path, capsys):
    labels, scores = _files(tmp_path)
    assert cal.main(["validate", "--labels", str(labels)]) == 0
    assert "ok: 80 items" in capsys.readouterr().out
    assert cal.main(["run", "--labels", str(labels), "--scores", str(scores)]) == 0
    out = capsys.readouterr().out
    assert "PROPOSED VERDICT: usable" in out and "kappa" in out and f"rubric {RUBRIC_HASH}" in out


def test_cli_exit_codes(tmp_path, capsys):
    labels, scores = _files(tmp_path, n_bad=10, n_good=10)
    assert cal.main(["run", "--labels", str(labels), "--scores", str(scores)]) == 1  # no verdict possible
    assert cal.main(["validate", "--labels", str(tmp_path / "missing.jsonl")]) == 2
    assert cal.main(["run", "--labels", str(labels)]) == 2  # no judge key and no saved scores
    assert "API key is required" in capsys.readouterr().err


def test_cli_json_output_parses(tmp_path, capsys):
    labels, scores = _files(tmp_path)
    cal.main(["run", "--labels", str(labels), "--scores", str(scores), "--json"])
    assert json.loads(capsys.readouterr().out)["verdict"] == "usable"


@respx.mock
def test_cli_record_puts_the_aggregates_with_the_admin_key(tmp_path, capsys, monkeypatch):
    labels, scores = _files(tmp_path)
    put = respx.put("http://gw/admin/evals/calibration").mock(
        return_value=httpx.Response(200, json={"status": "calibrated"})
    )
    rc = cal.main(
        ["run", "--labels", str(labels), "--scores", str(scores), "--record", "--base-url", "http://gw",
         "--admin-key", "adm", "--judge-model", "tier-2-fast", "--label-source", "unit"]
    )  # fmt: skip
    assert rc == 0 and "recorded: status=calibrated" in capsys.readouterr().out
    req = put.calls[0].request
    assert req.headers["X-Gateway-Admin-Key"] == "adm"
    sent = json.loads(req.content)
    assert sent["judge_model"] == "tier-2-fast" and sent["label_source"] == "unit"
    assert sent["tp"] + sent["fn"] == 40 and sent["fp"] + sent["tn"] == 40


@respx.mock
def test_cli_record_without_a_verdict_sends_nothing_and_a_refusal_is_an_error(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("GATEWAY_ADMIN_KEY", raising=False)
    labels, scores = _files(tmp_path, n_bad=10, n_good=10)
    put = respx.put("http://gw/admin/evals/calibration").mock(return_value=httpx.Response(200, json={}))
    cal.main(record_args(labels, scores))
    assert put.call_count == 0
    labels, scores = _files(tmp_path)
    respx.put("http://gw/admin/evals/calibration").mock(return_value=httpx.Response(422, text="nope"))
    rc = cal.main(record_args(labels, scores))
    assert rc == 2 and "refused the record" in capsys.readouterr().err
    assert (
        cal.main(["run", "--labels", str(labels), "--scores", str(scores), "--record"]) == 2
    )  # no admin key


def test_a_judge_score_of_exactly_the_cutoff_counts_as_bad():
    """The alerts use le="0.25" (inclusive) and so must the calibration: 0.25 is "mostly wrong"."""
    items, scores = make_items(40, 40, agree=1.0)
    scores["i0"] = [0.25] * 3  # human bad, judge exactly on the cutoff
    scores["i40"] = [0.5] * 3  # human good, judge just above it
    c = cal.analyze(items, scores)["confusion"]
    assert c == {"tp": 40, "fn": 0, "fp": 0, "tn": 40}
