"""
Phase 11a: tests for the offline eval harness (evals/).

Three layers:
  * pure units: suite schema, expectation checks, baseline comparison;
  * the runner and CLI against an in-process FAKE gateway + mock (a small ASGI app that
    models the behaviours the real ones have: tier chains, chaos, cache, upstream
    recording), so the harness's own logic -- cleanup, gating, skipping, exit codes -- is
    tested without a network;
  * consistency between the committed suites and the repo's real config, so a suite
    cannot drift from config/teams.yaml, config/tiers.yaml or app/core/policy.py.

What the real gateway does is verified by running the harness against it (evals.yml).
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from evals import cli, report
from evals.checks import Observation, content_of, evaluate
from evals.runner import RunConfig, Runner, RunnerError
from evals.schema import KNOWN_CAPABILITIES, SuiteError, load_suites, substitute

_ROOT = Path(__file__).resolve().parents[2]
_SUITES = _ROOT / "evals" / "suites"
_DEMO_KEY = "sk-gw-datascience-demo-001"


# ------------------------------------------------------------------ helpers


def _write(tmp_path: Path, name: str, text: str) -> Path:
    d = tmp_path / "suites"
    d.mkdir(exist_ok=True)
    (d / name).write_text(text)
    return d


_MIN_SUITE = """
suite: demo
cases:
  - id: one
    request: {messages: [{role: user, content: hi}]}
    expect: {status: 200}
"""


class FakeStack:
    """A gateway + mock-providers stand-in. One app so both clients share state."""

    def __init__(self, *, recorder=True, honour_cache=True, chain=None, redact=True) -> None:
        self.team = {
            "team_id": "data-science",
            "rpm_cap": 100,
            "tpm_cap": 50000,
            "semantic_cache_enabled": False,
        }
        self.chain = chain or [
            "openai:gpt-5.6-sol",
            "anthropic:claude-sonnet-5",
            "ollama:llama3.2",
            "gemini:gemini-3.6-flash",
        ]
        self.chaos: dict[str, float] = {}
        self.cache: set[str] = set()
        self.log: list[dict] = []
        self.circuits = [{"provider": "openai", "model": "m", "state": "closed"}]
        self.recorder, self.honour_cache, self.redact = recorder, honour_cache, redact
        self.chaos_resets = 0
        self.app = self._build()

    def _build(self) -> FastAPI:
        app = FastAPI()
        s = self

        @app.get("/readyz")
        async def readyz():
            return {"ok": True}

        @app.get("/healthz")
        async def healthz():
            return {"status": "ok"}

        @app.get("/admin/circuits")
        async def circuits():
            return s.circuits

        @app.get("/admin/limits/{team}")
        async def get_limits(team: str):
            return s.team

        @app.patch("/admin/limits/{team}")
        async def patch_limits(team: str, request: Request):
            s.team.update(await request.json())
            return s.team

        @app.post("/_chaos/config")
        async def chaos_set(request: Request):
            body = await request.json()
            s.chaos[body["provider"]] = body.get("error_rate", 1.0)
            return body

        @app.post("/_chaos/reset")
        async def chaos_reset():
            s.chaos.clear()
            s.chaos_resets += 1
            return {"cleared": "all"}

        @app.get("/_requests")
        async def requests_(since_seq: int = 0, limit: int = 200):
            if not s.recorder:
                raise HTTPException(404)
            latest = s.log[-1]["seq"] if s.log else 0
            return {"latest_seq": latest, "requests": [e for e in s.log if e["seq"] > since_seq][-limit:]}

        @app.post("/v1/chat/completions")
        async def chat(request: Request):
            if request.headers.get("x-gateway-api-key") != _DEMO_KEY:
                return JSONResponse({"detail": {"error": {"type": "invalid_api_key"}}}, status_code=401)
            body = await request.json()
            model = body["model"]
            if model == "openai:gpt-5.6-terra":
                return JSONResponse({"detail": {"error": {"type": "model_not_allowed"}}}, status_code=403)
            chain = s.chain if model.startswith("tier-") else [model]
            text = body["messages"][-1]["content"]
            key = f"{model}|{text}|{body.get('temperature')}"
            if (
                s.honour_cache
                and s.team["semantic_cache_enabled"]
                and key in s.cache
                and (body.get("temperature") or 0) <= 0.3
            ):
                return JSONResponse(
                    {"choices": [{"message": {"content": "mock response (cached)"}}]},
                    headers={"X-Gateway-Cache": "hit", "X-Gateway-Served-Model": f"cache:{chain[0]}"},
                )
            for link in chain:
                provider = link.split(":", 1)[0]
                payload_text = (_POLICY + re_redact(text)) if s.redact else text
                s.log.append(
                    {"seq": len(s.log) + 1, "provider": provider, "payload": {"input": payload_text}}
                )
                if s.chaos.get(provider, 0.0) >= 1.0:
                    continue
                s.cache.add(key)
                return JSONResponse(
                    {"choices": [{"message": {"content": "This is a mock response"}}]},
                    headers={"X-Gateway-Served-Model": link},
                )
            return JSONResponse(
                {"detail": {"error": {"type": "fallback_chain_exhausted", "chain": chain}}}, status_code=503
            )

        return app

    def clients(self) -> tuple[httpx.AsyncClient, httpx.AsyncClient]:
        mk = lambda: httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://fake")  # noqa: E731
        return mk(), mk()


_POLICY = "You are an enterprise assistant for the Data Science team. Answer concisely.\n"


def re_redact(text: str) -> str:
    import re

    text = re.sub(r"[\w.+-]+@[\w-]+\.\w+", "[REDACTED_EMAIL]", text)
    text = re.sub(r"\b\d{3}-\d{2}-\d{4}\b", "[REDACTED_SSN]", text)
    return re.sub(r"\b\d{3}-\d{3}-\d{4}\b", "[REDACTED_PHONE]", text)


def _config(**kw) -> RunConfig:
    base = {"admin_key": "k", "wait_circuits_seconds": 0.0, "run_id": "rid"}
    base.update(kw)
    return RunConfig(**base)


def _run(stack: FastAPI | FakeStack, suites, *, only=None, **cfg_kw):
    async def go():
        gw, mk = stack.clients()
        async with gw, mk:
            return await Runner(_config(**cfg_kw), gw, mk).run(suites, only=only)

    return asyncio.run(go())


@pytest.fixture(scope="module")
def real_suites():
    return load_suites(_SUITES)


# --------------------------------------------------------------- schema


def test_the_committed_suites_load_and_fallback_runs_last(real_suites):
    names = [s.name for s in real_suites]
    assert names[-1] == "fallback", "fallback opens circuit breakers, so it must run last"
    assert len({c.id for s in real_suites for c in s.cases}) == sum(len(s.cases) for s in real_suites)


def test_unknown_expect_key_is_rejected_not_ignored(tmp_path):
    d = _write(tmp_path, "a.yaml", _MIN_SUITE.replace("{status: 200}", "{status: 200, served_modle: x}"))
    with pytest.raises(SuiteError, match="served_modle"):
        load_suites(d)


def test_duplicate_case_ids_are_rejected(tmp_path):
    d = _write(tmp_path, "a.yaml", _MIN_SUITE + _MIN_SUITE.split("cases:")[1])
    with pytest.raises(SuiteError, match="duplicate case id"):
        load_suites(d)


def test_duplicate_suite_names_across_files_are_rejected(tmp_path):
    _write(tmp_path, "a.yaml", _MIN_SUITE)
    d = _write(tmp_path, "b.yaml", _MIN_SUITE)
    with pytest.raises(SuiteError, match="duplicate suite name"):
        load_suites(d)


def test_unknown_capability_is_rejected(tmp_path):
    d = _write(tmp_path, "a.yaml", _MIN_SUITE.replace("cases:", "requires: [telepathy]\ncases:", 1))
    with pytest.raises(SuiteError, match="telepathy"):
        load_suites(d)


def test_upstream_checks_force_the_suite_to_declare_request_recorder(tmp_path):
    d = _write(tmp_path, "a.yaml", _MIN_SUITE.replace("{status: 200}", "{upstream_contains: [x]}"))
    with pytest.raises(SuiteError, match="request_recorder"):
        load_suites(d)


def test_steps_and_shorthand_cannot_be_mixed(tmp_path):
    bad = _MIN_SUITE + "    steps:\n      - expect: {status: 200}\n"
    with pytest.raises(SuiteError, match="either `steps`"):
        load_suites(_write(tmp_path, "a.yaml", bad))


def test_chaos_rule_without_a_provider_is_rejected(tmp_path):
    bad = _MIN_SUITE + "    chaos: [{error_rate: 1.0}]\n"
    with pytest.raises(SuiteError, match="provider"):
        load_suites(_write(tmp_path, "a.yaml", bad))


def test_empty_directory_and_empty_expect_are_rejected(tmp_path):
    with pytest.raises(SuiteError, match="no suite files"):
        load_suites(tmp_path)
    d = _write(tmp_path, "a.yaml", _MIN_SUITE.replace("{status: 200}", "{}"))
    with pytest.raises(SuiteError, match="non-empty"):
        load_suites(d)


def test_substitute_replaces_in_strings_recursively_and_rejects_unknown_names():
    out = substitute({"a": ["x-{{run_id}}", {"b": "{{ run_id }}"}], "n": 3}, {"run_id": "R"})
    assert out == {"a": ["x-R", {"b": "R"}], "n": 3}
    with pytest.raises(SuiteError, match="nope"):
        substitute("{{nope}}", {"run_id": "R"})


# --------------------------------------------------------------- checks


def _obs(**kw) -> Observation:
    base = {
        "status": 200,
        "headers": {"x-gateway-served-model": "openai:m"},
        "body": {"choices": [{"message": {"content": 'hello {"a": 1}'}}]},
    }
    base.update(kw)
    return Observation(**base)


@pytest.mark.parametrize(
    ("expect", "obs_kw", "ok"),
    [
        ({"status": 200}, {}, True),
        ({"status": 200}, {"status": 503}, False),
        ({"served_model": "openai:m"}, {}, True),
        ({"served_model": "anthropic:m"}, {}, False),
        ({"served_provider": "openai"}, {}, True),
        ({"served_provider": "ollama"}, {}, False),
        ({"cache": "miss"}, {}, True),
        ({"cache": "hit"}, {}, False),
        ({"cache": "hit"}, {"headers": {"x-gateway-cache": "hit"}}, True),
        ({"cache": "miss"}, {"headers": {"x-gateway-cache": "hit"}}, False),
        ({"content_contains": ["hello"]}, {}, True),
        ({"content_contains": ["hello", "absent"]}, {}, False),
        ({"content_excludes": ["absent"]}, {}, True),
        ({"content_excludes": ["hello"]}, {}, False),
        ({"content_regex": r"hel+o"}, {}, True),
        ({"content_regex": r"^bye"}, {}, False),
        ({"max_latency_ms": 100}, {"latency_ms": 50.0}, True),
        ({"max_latency_ms": 100}, {"latency_ms": 150.0}, False),
        ({"upstream_contains": ["x"]}, {"upstream_text": "xyz"}, True),
        ({"upstream_contains": ["q"]}, {"upstream_text": "xyz"}, False),
        ({"upstream_excludes": ["q"]}, {"upstream_text": "xyz"}, True),
        ({"upstream_excludes": ["x"]}, {"upstream_text": "xyz"}, False),
        ({"upstream_contains": ["x"]}, {"upstream_text": None}, False),
        ({"upstream_excludes": ["x"]}, {"upstream_text": None}, False),
    ],
)
def test_checks_pass_and_fail_as_specified(expect, obs_kw, ok):
    assert (evaluate(expect, _obs(**obs_kw)) == []) is ok


def test_json_valid_check():
    good = Observation(status=200, body={"choices": [{"message": {"content": '{"a": 1}'}}]})
    bad = Observation(status=200, body={"choices": [{"message": {"content": "not json"}}]})
    assert evaluate({"json_valid": True}, good) == [] and evaluate({"json_valid": True}, bad)
    assert evaluate({"json_valid": False}, bad) == []


def test_error_checks_read_both_wrapped_and_bare_error_bodies():
    wrapped = Observation(status=503, body={"detail": {"error": {"type": "boom", "chain": ["a", "b"]}}})
    bare = Observation(status=503, body={"error": {"type": "boom", "chain": ["a", "b"]}})
    for obs in (wrapped, bare):
        assert evaluate({"error_type": "boom", "error_chain": ["a", "b"]}, obs) == []
        assert evaluate({"error_type": "other"}, obs)
        assert evaluate({"error_chain": ["b", "a"]}, obs), "chain ORDER is part of the contract"
    assert evaluate({"error_type": "boom"}, Observation(status=503, body=None))


def test_a_transport_error_fails_every_expectation_with_one_clear_message():
    out = evaluate(
        {"status": 200, "cache": "miss"}, Observation(status=None, transport_error="ConnectError: refused")
    )
    assert [f.key for f in out] == ["transport"] and "refused" in out[0].message


def test_content_checks_fail_loudly_when_there_is_no_assistant_content():
    obs = Observation(status=200, body={"unexpected": True})
    assert content_of(obs.body) is None
    for expect in (
        {"content_contains": ["a"]},
        {"content_excludes": ["a"]},
        {"content_regex": "a"},
        {"json_valid": True},
    ):
        assert evaluate(expect, obs)


def test_every_schema_key_has_a_check_and_vice_versa():
    from evals.checks import CHECKS
    from evals.schema import EXPECT_KEYS

    assert set(CHECKS) == set(EXPECT_KEYS)


# --------------------------------------------------------------- runner


def test_a_full_run_against_a_faithful_stack_passes_and_leaves_no_trace(real_suites):
    stack = FakeStack()
    original = dict(stack.team)
    result = _run(stack, real_suites, declared_capabilities=frozenset({"cache"}))
    by_status = {r.id: r.status for r in result.results}
    assert {s for i, s in by_status.items() if not i.startswith("cache_semantic/")} == {"pass"}, by_status
    assert {s for i, s in by_status.items() if i.startswith("cache_semantic/")} == {"skip"}
    assert stack.team == original, "team caps and the cache flag must be restored"
    assert stack.chaos == {}, "chaos must be cleared"


def test_a_broken_stack_is_reported_failing_with_the_observed_values(real_suites):
    stack = FakeStack(
        chain=[
            "anthropic:claude-sonnet-5",
            "openai:gpt-5.6-sol",
            "ollama:llama3.2",
            "gemini:gemini-3.6-flash",
        ]
    )
    result = _run(stack, real_suites, only={"routing/tier1-primary"})
    (case,) = result.results
    assert case.status == "fail"
    assert "anthropic:claude-sonnet-5" in case.steps[0].failures[0].message
    assert case.steps[0].summary["served_model"] == "anthropic:claude-sonnet-5"


def test_a_failed_step_stops_the_case_and_chaos_is_still_cleared(tmp_path):
    suite = load_suites(
        _write(
            tmp_path,
            "a.yaml",
            """
suite: demo
defaults: {api_key: %s, model: tier-1}
cases:
  - id: two-steps
    chaos: [{provider: openai}]
    steps:
      - request: {messages: [{role: user, content: a}]}
        expect: {status: 418}
      - request: {messages: [{role: user, content: b}]}
        expect: {status: 200}
"""
            % _DEMO_KEY,
        )
    )
    stack = FakeStack()
    result = _run(stack, suite)
    (case,) = result.results
    assert case.status == "fail" and len(case.steps) == 1, "step 2 must not run after step 1 fails"
    assert stack.chaos == {}
    assert stack.chaos_resets >= 2, "chaos must be cleared when the case ends, not only at run end"


def test_the_team_is_restored_even_when_a_case_blows_up(tmp_path, monkeypatch):
    suite = load_suites(
        _write(
            tmp_path,
            "a.yaml",
            _MIN_SUITE.replace("cases:", "defaults: {api_key: %s, model: m}\ncases:" % _DEMO_KEY, 1),
        )
    )
    stack = FakeStack()
    original = dict(stack.team)

    async def boom(self, *a, **k):
        raise KeyError("harness bug")

    monkeypatch.setattr(Runner, "_run_case", boom)
    with pytest.raises(KeyError):
        _run(stack, suite)
    assert stack.team == original


def test_a_suite_missing_a_capability_is_skipped_not_failed(real_suites):
    result = _run(FakeStack(recorder=False), real_suites, only={"policy/email-is-redacted-before-it-leaves"})
    (case,) = result.results
    assert case.status == "skip" and "request_recorder" in case.reason


def test_required_capabilities_that_are_missing_abort_the_run(real_suites):
    with pytest.raises(RunnerError, match="required capabilities not available"):
        _run(FakeStack(recorder=False), real_suites, required_capabilities=frozenset({"request_recorder"}))
    with pytest.raises(RunnerError, match="cache"):
        _run(FakeStack(), real_suites, required_capabilities=frozenset({"cache"}))


def test_the_cache_flag_is_only_turned_on_when_a_selected_suite_needs_it(real_suites):
    class Spy(FakeStack):
        flag_seen = False

    stack = Spy()
    orig = stack.app.router.routes

    async def go(only, caps):
        gw, mk = stack.clients()
        async with gw, mk:
            runner = Runner(_config(declared_capabilities=frozenset(caps)), gw, mk)
            seen = []
            real_patch = runner._patch_team

            async def spy(body):
                seen.append(dict(body))
                await real_patch(body)

            runner._patch_team = spy
            await runner.run(real_suites, only=only)
            return seen

    assert orig
    no_cache = asyncio.run(go({"routing/tier1-primary"}, []))
    assert (
        all("semantic_cache_enabled" not in b or b["semantic_cache_enabled"] is False for b in no_cache[:1])
        and "semantic_cache_enabled" not in no_cache[0]
    )
    with_cache = asyncio.run(go({"cache_exact/identical-request-hits"}, ["cache"]))
    assert with_cache[0]["semantic_cache_enabled"] is True


def test_open_circuits_abort_the_run_instead_of_producing_misleading_results(real_suites):
    stack = FakeStack()
    stack.circuits = [{"provider": "openai", "model": "m", "state": "open"}]
    with pytest.raises(RunnerError, match="circuits still not closed"):
        _run(stack, real_suites)


def test_a_missing_admin_key_and_an_unreachable_gateway_are_runner_errors(real_suites):
    with pytest.raises(RunnerError, match="admin key"):
        _run(FakeStack(), real_suites, admin_key="")

    async def go():
        dead = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ConnectError("refused"))),
            base_url="http://x",
        )
        async with dead:
            await Runner(_config(), dead, dead).run(real_suites)

    with pytest.raises(RunnerError, match="cannot reach"):
        asyncio.run(go())


def test_upstream_checks_see_only_the_requests_the_step_caused(real_suites):
    stack = FakeStack()
    # An old email-bearing request already in the log must not satisfy or poison the next step.
    stack.log.append({"seq": 1, "provider": "openai", "payload": {"input": "jane@example.com"}})
    result = _run(stack, real_suites, only={"policy/text-without-pii-is-left-alone"})
    assert result.results[0].status == "pass"


def test_a_redaction_regression_is_caught_by_the_policy_suite(real_suites):
    result = _run(FakeStack(redact=False), real_suites, only={"policy/email-is-redacted-before-it-leaves"})
    (case,) = result.results
    assert case.status == "fail"
    assert any(f.key == "upstream_excludes" for f in case.steps[0].failures)


def test_a_cache_regression_is_caught(real_suites):
    result = _run(
        FakeStack(honour_cache=False),
        real_suites,
        only={"cache_exact/identical-request-hits"},
        declared_capabilities=frozenset({"cache"}),
    )
    assert result.results[0].status == "fail" and result.results[0].steps[-1].index == 1


# --------------------------------------------------------------- report


def _result(**statuses) -> object:
    from evals.runner import CaseResult, RunResult

    return RunResult(
        run_id="r",
        capabilities=[],
        results=[CaseResult(id=i.replace("__", "/"), suite="s", status=s) for i, s in statuses.items()],
    )


def test_compare_classifies_every_kind_of_change():
    baseline = {
        "s/ok": "pass",
        "s/regress": "pass",
        "s/known": "fail",
        "s/gone": "pass",
        "s/skipped": "pass",
        "s/fixed": "fail",
    }
    result = _result(
        s__ok="pass",
        s__regress="fail",
        s__known="fail",
        s__skipped="skip",
        s__fixed="pass",
        s__brand_new="fail",
        s__new_ok="pass",
    )
    v = report.compare(result, baseline)
    assert v.regressions == ["s/regress"]
    assert v.new_failures == ["s/brand_new"]
    assert v.dropped == ["s/gone"]
    assert v.improved == ["s/fixed"] and v.new_passing == ["s/new_ok"]
    assert not v.gate_ok and v.baseline_stale
    assert "s/skipped" not in v.dropped, "a skipped case is not a deleted case"


def test_a_known_failure_does_not_fail_the_gate_but_a_fixed_one_marks_the_baseline_stale():
    v = report.compare(_result(s__a="fail", s__b="pass"), {"s/a": "fail", "s/b": "pass"})
    assert v.gate_ok and not v.baseline_stale
    v2 = report.compare(_result(s__a="pass"), {"s/a": "fail"})
    assert v2.gate_ok and v2.baseline_stale


def test_build_and_load_baseline_round_trip_and_exclude_skips(tmp_path):
    built = report.build_baseline(_result(s__a="pass", s__b="fail", s__c="skip"))
    assert built["cases"] == {"s/a": "pass", "s/b": "fail"}
    p = tmp_path / "b.json"
    p.write_text(json.dumps(built))
    assert report.load_baseline(p) == built["cases"]
    assert report.load_baseline(tmp_path / "missing.json") == {}
    p.write_text(json.dumps({"version": 99, "cases": {}}))
    with pytest.raises(ValueError, match="version"):
        report.load_baseline(p)


def test_markdown_names_failures_and_the_gate():
    from evals.checks import Failure
    from evals.runner import CaseResult, RunResult, StepResult

    r = RunResult(
        run_id="r",
        capabilities=[],
        results=[
            CaseResult(
                id="s/x",
                suite="s",
                status="fail",
                steps=[
                    StepResult(0, False, [Failure("status", "status 500, expected 200")], {"status": 500})
                ],
            )
        ],
    )
    md = report.render_markdown(r, report.compare(r, {"s/x": "pass"}))
    assert "status 500, expected 200" in md and "Gate: FAIL" in md and "`s/x`" in md


# --------------------------------------------------------------- cli


def test_validate_and_list_exit_zero_on_the_real_suites(capsys):
    assert cli.main(["validate"]) == 0
    assert cli.main(["list"]) == 0
    assert "fallback/primary-down-uses-secondary" in capsys.readouterr().out


def test_a_bad_suite_directory_exits_two(tmp_path, capsys):
    assert cli.main(["validate", "--suites", str(tmp_path)]) == 2
    assert "suite error" in capsys.readouterr().err


def _cli_run(stack, tmp_path, *extra, baseline=None):
    gw, mk = stack.clients()
    b = tmp_path / "baseline.json"
    if baseline is not None:
        b.write_text(json.dumps({"version": 1, "cases": baseline}))
    code = cli.main(
        ["run", "--admin-key", "k", "--wait-circuits", "0", "--baseline", str(b), *extra], gateway=gw, mock=mk
    )
    return code, b


def _all_pass_baseline(stack_cls=FakeStack):
    result = _run(stack_cls(), load_suites(_SUITES), declared_capabilities=frozenset({"cache"}))
    return {r.id: r.status for r in result.results if r.status != "skip"}


def test_cli_exits_zero_when_nothing_regressed_and_one_when_something_did(tmp_path):
    baseline = _all_pass_baseline()
    assert _cli_run(FakeStack(), tmp_path, "--has", "cache", baseline=baseline)[0] == 0
    broken = FakeStack(
        chain=[
            "anthropic:claude-sonnet-5",
            "openai:gpt-5.6-sol",
            "ollama:llama3.2",
            "gemini:gemini-3.6-flash",
        ]
    )
    assert _cli_run(broken, tmp_path, "--has", "cache", baseline=baseline)[0] == 1


def test_cli_without_a_baseline_requires_every_case_to_pass(tmp_path):
    assert _cli_run(FakeStack(), tmp_path, "--has", "cache")[0] == 0
    assert _cli_run(FakeStack(redact=False), tmp_path, "--has", "cache")[0] == 1


def test_cli_update_baseline_writes_it_but_refuses_to_bless_failures(tmp_path):
    code, path = _cli_run(FakeStack(), tmp_path, "--has", "cache", "--update-baseline")
    assert code == 0 and json.loads(path.read_text())["cases"]["routing/tier1-primary"] == "pass"
    code, _ = _cli_run(
        FakeStack(redact=False),
        tmp_path / "x" if (tmp_path / "x").mkdir() is None else tmp_path,
        "--has",
        "cache",
        "--update-baseline",
    )
    assert code == 1
    code, path3 = _cli_run(
        FakeStack(redact=False), tmp_path, "--has", "cache", "--update-baseline", "--accept-failures"
    )
    assert code == 0 and "fail" in json.loads(path3.read_text())["cases"].values()


def test_cli_update_baseline_drops_cases_that_no_longer_exist_in_any_suite(tmp_path):
    code, path = _cli_run(
        FakeStack(),
        tmp_path,
        "--has",
        "cache",
        "--only",
        "routing/tier1-primary",
        "--update-baseline",
        baseline={
            "routing/tier1-primary": "pass",
            "routing/deleted-case": "pass",
            "fallback/primary-down-uses-secondary": "pass",
        },
    )
    cases = json.loads(path.read_text())["cases"]
    assert code == 0
    assert "routing/deleted-case" not in cases, "a case removed from the suites must not linger as 'dropped'"
    assert cases["fallback/primary-down-uses-secondary"] == "pass", (
        "an existing case outside --only is preserved"
    )


def test_a_partial_run_is_not_failed_for_cases_it_did_not_select(tmp_path):
    baseline = _all_pass_baseline()
    code, _ = _cli_run(FakeStack(), tmp_path, "--has", "cache", "--only", "routing/*", baseline=baseline)
    assert code == 0


def test_a_partial_run_still_fails_on_a_regression_in_a_selected_case(tmp_path):
    baseline = _all_pass_baseline()
    broken = FakeStack(
        chain=[
            "anthropic:claude-sonnet-5",
            "openai:gpt-5.6-sol",
            "ollama:llama3.2",
            "gemini:gemini-3.6-flash",
        ]
    )
    assert _cli_run(broken, tmp_path, "--has", "cache", "--only", "routing/*", baseline=baseline)[0] == 1


def test_a_full_run_still_fails_when_a_baseline_case_vanished(tmp_path):
    baseline = {**_all_pass_baseline(), "routing/vanished": "pass"}
    assert _cli_run(FakeStack(), tmp_path, "--has", "cache", baseline=baseline)[0] == 1


def test_cli_update_baseline_preserves_cases_outside_only(tmp_path):
    code, path = _cli_run(
        FakeStack(),
        tmp_path,
        "--has",
        "cache",
        "--only",
        "routing/tier1-primary",
        "--update-baseline",
        baseline={"routing/tier1-primary": "fail", "fallback/primary-down-uses-secondary": "pass"},
    )

    cases = json.loads(path.read_text())["cases"]
    assert code == 0
    assert cases["routing/tier1-primary"] == "pass"
    assert cases["fallback/primary-down-uses-secondary"] == "pass"


def test_cli_exits_two_for_a_missing_required_capability_and_a_bad_only_pattern(tmp_path):
    assert _cli_run(FakeStack(recorder=False), tmp_path, "--require", "request_recorder")[0] == 2
    assert _cli_run(FakeStack(), tmp_path, "--only", "nothing/matches")[0] == 2


@pytest.mark.parametrize(
    "contents",
    [
        '{"version": 99, "cases": {}}',
        "{not-json",
        '{"version": 1, "cases": []}',
        '{"version": 1, "cases": {"case": "unknown"}}',
    ],
)
def test_cli_exits_two_for_an_invalid_baseline(tmp_path, capsys, contents):
    baseline = tmp_path / "baseline.json"
    baseline.write_text(contents)
    gw, mk = FakeStack().clients()

    code = cli.main(
        ["run", "--admin-key", "k", "--wait-circuits", "0", "--baseline", str(baseline)],
        gateway=gw,
        mock=mk,
    )

    assert code == 2
    assert "baseline error:" in capsys.readouterr().err


def test_cli_rejects_an_unknown_capability_name():
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["run", "--has", "telepathy"])


def test_cli_writes_the_json_report_and_markdown_summary(tmp_path):
    rj, md = tmp_path / "r.json", tmp_path / "s.md"
    code, _ = _cli_run(
        FakeStack(), tmp_path, "--has", "cache", "--report-json", str(rj), "--summary-md", str(md)
    )
    assert code == 0
    assert json.loads(rj.read_text())["cases"][0]["steps"][0]["summary"]["status"] in (200, 401, 403)
    assert "Gateway evals" in md.read_text()


# --------------------------------------------------- repo consistency


def _teams():
    return yaml.safe_load((_ROOT / "config" / "teams.yaml").read_text())["teams"]


def _tiers():
    return yaml.safe_load((_ROOT / "config" / "tiers.yaml").read_text())["tiers"]


def test_the_demo_key_in_the_suites_belongs_to_the_data_science_team(real_suites):
    import hashlib

    digest = "sha256:" + hashlib.sha256(_DEMO_KEY.encode()).hexdigest()
    assert _teams()["data-science"]["api_key_hash"] == digest
    for s in real_suites:
        assert s.defaults["api_key"] == _DEMO_KEY


def test_models_used_by_the_suites_are_allowed_for_the_team_or_deliberately_not(real_suites):
    allowed = set(_teams()["data-science"]["allowed_models"])
    deliberately_refused = {"openai:gpt-5.6-terra"}
    for s in real_suites:
        for c in s.cases:
            for i, step in enumerate(c.steps):
                model = step.model or s.defaults.get("model")
                if model in deliberately_refused:
                    assert step.expect.get("status") == 403, f"{c.id} step {i}"
                else:
                    assert model in allowed, f"{c.id} step {i}: {model} is not in the team's allow-list"
    assert deliberately_refused.isdisjoint(allowed)


def test_fallback_expectations_match_the_configured_chain_order(real_suites):
    chain = _tiers()["tier-1-reasoning"]["chain"]
    fb = {c.id: c for s in real_suites if s.name == "fallback" for c in s.cases}
    exp = lambda cid: fb[f"fallback/{cid}"].steps[0].expect  # noqa: E731
    assert exp("primary-down-uses-secondary")["served_model"] == chain[1]
    assert exp("primary-and-secondary-down-uses-ollama")["served_model"] == chain[2]
    assert exp("three-providers-down-uses-gemini")["served_model"] == chain[3]
    assert exp("every-provider-down-is-a-clean-error-naming-the-whole-chain")["error_chain"] == chain
    routing = {c.id: c for s in real_suites if s.name == "routing" for c in s.cases}
    assert routing["routing/tier1-primary"].steps[0].expect["served_model"] == chain[0]


def test_chaos_rules_take_down_exactly_the_providers_each_case_claims(real_suites):
    chain = _tiers()["tier-1-reasoning"]["chain"]
    providers = [link.split(":")[0] for link in chain]
    fb = {c.id.split("/")[1]: c for s in real_suites if s.name == "fallback" for c in s.cases}
    assert [r["provider"] for r in fb["primary-down-uses-secondary"].chaos] == providers[:1]
    assert [r["provider"] for r in fb["primary-and-secondary-down-uses-ollama"].chaos] == providers[:2]
    assert [r["provider"] for r in fb["three-providers-down-uses-gemini"].chaos] == providers[:3]
    assert [
        r["provider"] for r in fb["every-provider-down-is-a-clean-error-naming-the-whole-chain"].chaos
    ] == providers


def test_policy_suite_uses_the_real_prefix_and_redaction_tokens(real_suites):
    from app.core.policy import redact_pii

    prefix = _teams()["data-science"]["policy"]["system_prompt_prefix"]
    policy = {c.id.split("/")[1]: c for s in real_suites if s.name == "policy" for c in s.cases}
    for needle in policy["team-system-prompt-is-injected"].steps[0].expect["upstream_contains"]:
        assert needle in prefix
    assert _teams()["data-science"]["policy"]["pii_redaction"] is True
    for cid, secret, token in (
        ("email-is-redacted-before-it-leaves", "jane.doe@example.com", "[REDACTED_EMAIL]"),
        ("ssn-is-redacted-before-it-leaves", "123-45-6789", "[REDACTED_SSN]"),
        ("phone-number-is-redacted-before-it-leaves", "555-123-4567", "[REDACTED_PHONE]"),
    ):
        assert token in policy[cid].steps[0].expect["upstream_contains"]
        assert redact_pii(f"x {secret} y") == f"x {token} y", (
            "the suite's token no longer matches app.core.policy"
        )


def test_cache_suite_temperatures_straddle_the_configured_limit(real_suites):
    from app.core.config import GatewaySettings

    limit = GatewaySettings.model_fields["cache_max_temperature"].default
    exact = next(s for s in real_suites if s.name == "cache_exact")
    cases = {c.id.split("/")[1]: c for c in exact.cases}
    hot = cases["high-temperature-is-never-cached"].steps[0].request["temperature"]
    cold = cases["identical-request-hits"].steps[0].request["temperature"]
    assert hot > limit >= cold


def test_the_baseline_matches_the_suites():
    baseline = report.load_baseline(_ROOT / "evals" / "baseline.json")
    suites = load_suites(_SUITES)
    ids = {c.id for s in suites for c in s.cases}
    assert set(baseline) <= ids, f"baseline has cases that no longer exist: {sorted(set(baseline) - ids)}"
    ci_capabilities = {"cache", "request_recorder"}  # what evals.yml provides
    runnable = {c.id for s in suites if set(s.requires) <= ci_capabilities for c in s.cases}
    assert runnable <= set(baseline), (
        f"cases CI runs but the baseline lacks: {sorted(runnable - set(baseline))}"
    )
    assert set(baseline.values()) <= {"pass", "fail"}


def test_semantic_suite_is_not_in_the_baseline_until_it_has_been_run():
    baseline = report.load_baseline(_ROOT / "evals" / "baseline.json")
    assert not [i for i in baseline if i.startswith("cache_semantic/")]


# ------------------------------------------------ mock request recorder


@pytest.fixture()
def mock_modules():
    sys.path.insert(0, str(_ROOT / "deploy" / "mock-providers"))
    try:
        for name in ("main", "chaos", "recorder"):
            sys.modules.pop(name, None)
        import main as mock_main  # type: ignore
        import recorder as mock_recorder  # type: ignore

        yield mock_main, mock_recorder
    finally:
        sys.path.remove(str(_ROOT / "deploy" / "mock-providers"))
        for name in ("main", "chaos", "recorder"):
            sys.modules.pop(name, None)


def test_recorder_is_bounded_ordered_and_filterable(mock_modules):
    _, rec = mock_modules
    r = rec.RequestRecorder(maxlen=3)
    for i in range(5):
        r.record(provider="openai" if i % 2 == 0 else "ollama", model="m", payload={"i": i})
    snap = r.snapshot()
    assert [e["payload"]["i"] for e in snap["requests"]] == [2, 3, 4] and snap["latest_seq"] == 5
    assert [e["payload"]["i"] for e in r.snapshot(since_seq=3)["requests"]] == [3, 4]
    assert [e["payload"]["i"] for e in r.snapshot(provider="ollama")["requests"]] == [3]
    r.clear()
    assert r.snapshot()["requests"] == []


def test_every_mock_provider_route_records_its_request_body(mock_modules):
    from fastapi.testclient import TestClient

    mock_main, _ = mock_modules
    with TestClient(mock_main.app) as c:
        c.post("/openai/v1/responses", json={"model": "gpt-x", "input": "o-marker"})
        c.post(
            "/anthropic/v1/messages",
            json={
                "model": "claude-x",
                "messages": [{"role": "user", "content": "a-marker"}],
                "max_tokens": 5,
            },
        )
        c.post(
            "/ollama/api/chat",
            json={"model": "llama-x", "messages": [{"role": "user", "content": "l-marker"}]},
        )
        c.post(
            "/gemini/v1beta/models/gem-x:generateContent",
            json={"contents": [{"parts": [{"text": "g-marker"}]}]},
        )
        got = c.get("/_requests").json()
        seen = {e["provider"]: json.dumps(e["payload"]) for e in got["requests"]}
        assert {"o-marker", "a-marker", "l-marker", "g-marker"} == {
            m for m in ("o-marker", "a-marker", "l-marker", "g-marker") if any(m in v for v in seen.values())
        }
        assert set(seen) == {"openai", "anthropic", "ollama", "gemini"}
        assert c.get("/_requests", params={"provider": "ollama"}).json()["requests"][0]["model"] == "llama-x"
        later = c.get("/_requests", params={"since_seq": got["latest_seq"]}).json()
        assert later["requests"] == []
        c.post("/_requests/reset")
        assert c.get("/_requests").json()["requests"] == []


def test_a_request_that_chaos_rejects_is_still_recorded(mock_modules):
    from fastapi.testclient import TestClient

    mock_main, _ = mock_modules
    with TestClient(mock_main.app) as c:
        c.post("/_chaos/config", json={"provider": "openai", "model": "*", "error_rate": 1.0})
        resp = c.post("/openai/v1/responses", json={"model": "gpt-x", "input": "rejected-marker"})
        assert resp.status_code == 503
        assert "rejected-marker" in json.dumps(c.get("/_requests").json())
        c.post("/_chaos/reset")


def test_the_mock_image_ships_the_recorder():
    dockerfile = (_ROOT / "deploy" / "mock-providers" / "Dockerfile").read_text()
    assert "recorder.py" in dockerfile and "chaos.py" in dockerfile and "main.py" in dockerfile


# --------------------------------------------------- workflow + compose


def _wf():
    return yaml.safe_load((_ROOT / ".github" / "workflows" / "evals.yml").read_text())


def test_evals_workflow_cannot_skip_the_suites_it_exists_to_run():
    steps = _wf()["jobs"]["gateway-evals"]["steps"]
    run = next(s["run"] for s in steps if s.get("name") == "Run the evals")
    assert "--require cache,request_recorder" in " ".join(run.split())
    assert "--has cache" in run and "semantic_cache" not in run, (
        "the semantic suite is deliberately not enabled yet"
    )
    assert any("python -m evals validate" in s.get("run", "") for s in steps)


def test_evals_workflow_pins_toolchain_and_always_cleans_up():
    job = _wf()["jobs"]["gateway-evals"]
    assert job["timeout-minutes"] <= 20
    assert _wf()["permissions"] == {"contents": "read"}
    down = next(s for s in job["steps"] if s.get("name") == "Stop the stack")
    assert down["if"] == "always()" and "down -v" in down["run"]
    dump = next(s for s in job["steps"] if s.get("name") == "Dump service logs on failure")
    assert dump["if"] == "failure()"
    up = next(s["run"] for s in job["steps"] if s.get("name", "").startswith("Start redis"))
    assert "--wait" in up and all(svc in up for svc in ("redis", "mock-providers", "gateway"))
    triggers = _wf().get("on", _wf().get(True))
    for event in ("push", "pull_request"):
        for path in ("evals/**", "app/**", "config/**", "deploy/mock-providers/**", "deploy/evals/**"):
            assert path in triggers[event]["paths"]


def test_compose_override_matches_what_the_workflow_and_suites_assume():
    override = yaml.safe_load((_ROOT / "deploy" / "evals" / "docker-compose.evals.yml").read_text())
    env = override["services"]["gateway"]["environment"]
    assert env["CACHE_ENABLED"] == "true" and env["CACHE_SEMANTIC_ENABLED"] == "false"
    assert env["HEALTH_CHECK_ENABLED"] == "false"
    base = yaml.safe_load((_ROOT / "docker-compose.yml").read_text())["services"]
    assert {"redis", "mock-providers", "gateway"} <= set(base)
    assert "deploy/evals/docker-compose.evals.yml" in _wf()["jobs"]["gateway-evals"]["env"]["COMPOSE"]


def test_known_capabilities_are_all_exercised_by_some_suite(real_suites):
    used = {c for s in real_suites for c in s.requires}
    assert used == set(KNOWN_CAPABILITIES)


@pytest.mark.parametrize(
    ("verdict_kw", "gate"),
    [
        ({}, True),
        ({"improved": ["a"], "new_passing": ["b"]}, True),
        ({"regressions": ["a"]}, False),
        ({"new_failures": ["a"]}, False),
        ({"dropped": ["a"]}, False),
    ],
)
def test_gate_blocks_on_each_of_regression_new_failure_and_dropped_case(verdict_kw, gate):
    assert report.Verdict(**verdict_kw).gate_ok is gate


def test_one_cases_chaos_does_not_leak_into_the_next_case(tmp_path):
    suite = load_suites(
        _write(
            tmp_path,
            "a.yaml",
            """
suite: demo
defaults: {api_key: %s, model: tier-1}
cases:
  - id: openai-down
    chaos: [{provider: openai}]
    request: {messages: [{role: user, content: a}]}
    expect: {served_provider: anthropic}
  - id: healthy-after
    request: {messages: [{role: user, content: b}]}
    expect: {served_provider: openai}
"""
            % _DEMO_KEY,
        )
    )
    result = _run(FakeStack(), suite)
    assert {r.id: r.status for r in result.results} == {
        "demo/openai-down": "pass",
        "demo/healthy-after": "pass",
    }
