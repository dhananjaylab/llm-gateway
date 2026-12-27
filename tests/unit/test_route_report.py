"""Phase 12c: advisory ranking logic and the evals.route_report CLI."""

from __future__ import annotations

import json

import fakeredis
import pytest

from app.routing.compare import build_report
from app.routing.ranking import (
    CANARY_CANDIDATE,
    DO_NOT_SWITCH,
    INSUFFICIENT,
    NO_BENEFIT,
    advise,
    build_ranking,
    group_pairs,
    parse_pair,
)
from evals import route_report


def _rec(i, *, route="tier-1", cand="openai:gpt-5.4", p_fmt=1.0, c_fmt=1.0, lat=(1000, 500), cost=(1.0, 0.5)):
    return {
        "route": route,
        "rule_candidate": cand,
        "scores_primary": json.dumps({"format": p_fmt, "truncation": 1.0}),
        "scores_candidate": json.dumps({"format": c_fmt, "truncation": 1.0}),
        "latency_ms_primary": str(lat[0]),
        "latency_ms_candidate": str(lat[1]),
        "cost_primary": str(cost[0]),
        "cost_candidate": str(cost[1]),
    }


def _many(n, **kw):
    return [_rec(i, **kw) for i in range(n)]


def _advice(records):
    (row,) = build_ranking(records)["rows"]
    return row


def test_clean_cheaper_candidate_with_enough_pairs_is_a_canary_candidate_never_a_switch():
    row = _advice(_many(400))
    assert row["advice"] == CANARY_CANDIDATE
    assert "switch" not in " ".join(row["reasons"]).lower() and row["advice"] != "switch"
    assert row["cost_ratio"] == 0.5 and row["latency_ratio_median"] == 0.5


def test_a_measurably_worse_candidate_is_do_not_switch_even_if_cheaper():
    recs = [_rec(i, p_fmt=1.0, c_fmt=0.0 if i % 2 == 0 else 1.0) for i in range(200)]
    row = _advice(recs)
    assert row["advice"] == DO_NOT_SWITCH and "format" in row["reasons"][0]


def test_too_few_pairs_is_insufficient_not_safe():
    assert _advice(_many(10))["advice"] == INSUFFICIENT
    assert build_ranking([])["rows"] == []


def test_fewer_pairs_than_needed_for_the_regression_that_matters_is_insufficient():
    # 30 pairs clears MIN_PAIRS, but a 5% regression on a 10%-bad baseline needs far more
    recs = [_rec(i, p_fmt=0.0 if i % 10 == 0 else 1.0, c_fmt=0.0 if i % 10 == 0 else 1.0) for i in range(40)]
    row = _advice(recs)
    assert row["advice"] == INSUFFICIENT and row["pairs_needed"] and row["pairs_needed"] > 40


def test_no_gain_is_no_clear_benefit():
    assert _advice(_many(400, lat=(1000, 1000), cost=(1.0, 1.0)))["advice"] == NO_BENEFIT


def test_a_penalty_offsets_a_gain():
    row = _advice(_many(400, lat=(1000, 2000), cost=(1.0, 0.5)))  # cheaper but 2x slower
    assert row["advice"] == NO_BENEFIT and "offsets" in row["reasons"][0]


def test_missing_cost_and_latency_cannot_produce_a_canary_candidate():
    recs = []
    for r in _many(400):
        r = dict(r)
        for k in ("cost_primary", "cost_candidate"):
            del r[k]
        recs.append(r)
    # latency still present and better -> allowed; remove it too
    row_lat = _advice(recs)
    assert row_lat["cost_ratio"] is None and row_lat["advice"] == CANARY_CANDIDATE
    flat = [{**r, "latency_ms_candidate": r["latency_ms_primary"]} for r in recs]
    assert _advice(flat)["advice"] == NO_BENEFIT


def test_threshold_edges():
    at = _advice(_many(400, lat=(1000, 1000), cost=(10.0, 9.0)))  # exactly 0.9
    assert at["advice"] == CANARY_CANDIDATE
    just_over = _advice(_many(400, lat=(1000, 1000), cost=(100.0, 91.0)))
    assert just_over["advice"] == NO_BENEFIT


def test_ranking_orders_by_advice_then_cost():
    recs = (
        _many(400, route="a", cand="m1", cost=(1.0, 0.7))
        + _many(400, route="b", cand="m2", cost=(1.0, 0.3))
        + _many(400, route="c", cand="m3", lat=(1000, 1000), cost=(1.0, 1.0))
        + _many(5, route="d", cand="m4")
        + [_rec(i, route="e", cand="m5", c_fmt=0.0) for i in range(200)]
    )
    rows = build_ranking(recs)["rows"]
    assert [(r["route"], r["advice"]) for r in rows] == [
        ("b", CANARY_CANDIDATE),
        ("a", CANARY_CANDIDATE),
        ("c", NO_BENEFIT),
        ("d", INSUFFICIENT),
        ("e", DO_NOT_SWITCH),
    ]


def test_grouping_by_route_and_candidate_and_malformed_records_are_counted():
    recs = _many(3, route="a", cand="m1") + _many(2, route="a", cand="m2") + [{"route": "a"}, {}, {"junk": 1}]
    recs.append({**_rec(0), "scores_primary": "not json"})
    groups, bad = group_pairs(recs)
    assert bad == 4
    assert {k: len(v) for k, v in groups.items() if k[0] == "a"} == {("a", "m1"): 3, ("a", "m2"): 2}


def test_parse_pair_accepts_dicts_and_json_strings():
    as_dict = {**_rec(0), "scores_primary": {"format": 1.0}, "scores_candidate": {"format": 0.0}}
    assert parse_pair(as_dict)["scores_candidate"] == {"format": 0.0}
    assert parse_pair(_rec(0))["cost_candidate"] == 0.5
    assert parse_pair({"scores_primary": "{}"}) is None


def test_advise_does_not_mutate_the_report():
    rep = build_report([parse_pair(r) for r in _many(100)])
    before = json.dumps(rep, sort_keys=True)
    advise(rep)
    assert json.dumps(rep, sort_keys=True) == before


# -- CLI -------------------------------------------------------------------------------------------


def _write(tmp_path, recs):
    p = tmp_path / "pairs.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in recs) + "\n\nnot-json\n")
    return str(p)


def test_cli_text_report_for_a_file(tmp_path, capsys):
    assert route_report.main(["--pairs-file", _write(tmp_path, _many(400))]) == 0
    out = capsys.readouterr().out
    assert "tier-1  ->  openai:gpt-5.4" in out and "advice : canary_candidate" in out
    assert "evals.canary_plan" in out and "1 malformed record(s) ignored." in out
    assert "worth a canary" in out and "Advisory only" in out


def test_cli_json_output(tmp_path, capsys):
    assert route_report.main(["--pairs-file", _write(tmp_path, _many(400)), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["rows"][0]["advice"] == CANARY_CANDIDATE and data["malformed_records"] == 1


def test_cli_empty_input_says_so(tmp_path, capsys):
    p = tmp_path / "e.jsonl"
    p.write_text("")
    assert route_report.main(["--pairs-file", str(p)]) == 0
    assert "No shadow pairs found" in capsys.readouterr().out


def test_cli_usage_errors(tmp_path, capsys):
    assert route_report.main(["--pairs-file", str(tmp_path / "missing.jsonl")]) == 2
    assert route_report.main(["--pairs-file", "x", "--delta", "2"]) == 2
    with pytest.raises(SystemExit):
        route_report.main([])
    with pytest.raises(SystemExit):
        route_report.main(["--pairs-file", "x", "--redis-url", "redis://x"])


async def test_load_redis_reads_the_stream_newest_first(monkeypatch):
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    for i in range(3):
        await r.xadd(route_report.STREAM_KEY, _rec(i, route=f"tier-{i}"))
    monkeypatch.setattr("redis.asyncio.from_url", lambda url, **kw: r)
    got = await route_report.load_redis("redis://x", 2)
    assert [g["route"] for g in got] == ["tier-2", "tier-1"]


def test_min_pairs_applies_even_when_the_pairs_needed_are_fewer():
    recs = [_rec(i, p_fmt=0.0 if i % 2 else 1.0, c_fmt=0.0 if i % 2 else 1.0) for i in range(25)]
    rep = build_report([parse_pair(r) for r in recs], delta=0.5)
    assert rep["scorers"]["format"]["pairs_needed_for_delta"] <= 25  # the needed-pairs rule alone would pass
    assert advise(rep)["advice"] == INSUFFICIENT


def test_a_cost_penalty_at_the_threshold_offsets_a_latency_gain():
    assert _advice(_many(400, lat=(1000, 500), cost=(10.0, 11.0)))["advice"] == NO_BENEFIT
    assert _advice(_many(400, lat=(1000, 500), cost=(100.0, 109.0)))["advice"] == CANARY_CANDIDATE


def test_records_without_route_or_candidate_are_malformed_not_grouped():
    ok = _rec(0)
    groups, bad = group_pairs([{**ok, "route": None}, {**ok, "rule_candidate": ""}, ok])
    assert bad == 2 and sum(len(v) for v in groups.values()) == 1


def test_cli_rejects_out_of_range_arguments_before_reading_anything(tmp_path, capsys):
    f = _write(tmp_path, _many(5))
    assert route_report.main(["--pairs-file", f, "--delta", "2"]) == 2
    assert route_report.main(["--pairs-file", f, "--delta", "0"]) == 2
    assert route_report.main(["--pairs-file", f, "--limit", "0"]) == 2
    assert "error:" in capsys.readouterr().err
