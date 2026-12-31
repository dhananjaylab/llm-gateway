"""Phase 11b: scripts/provision_eval_judge_team.py (the only way to create the judge team)."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import fakeredis

from app.core.auth import hash_api_key
from app.core.team_store import TeamConfigStore

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "provision_eval_judge_team.py"
_spec = importlib.util.spec_from_file_location("provision_eval_judge_team", SCRIPT)
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)


async def _provision(redis, **kw):
    args = {
        "team_id": "system-eval",
        "api_key": "sk-judge-1",
        "model": "tier-2-fast",
        "budget_usd": 25.0,
        "rpm_cap": 120,
        "tpm_cap": 200_000,
    }
    args.update(kw)
    return await script.provision(redis, **args)


async def test_provisioning_creates_a_team_the_judge_key_resolves_to():
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    await _provision(r)
    store = TeamConfigStore(r)
    team = await store.team_by_api_key_hash(hash_api_key("sk-judge-1"))
    assert team.team_id == "system-eval"
    assert team.allowed_models == ["tier-2-fast"], "least privilege: exactly the judge model"
    assert team.budget_cap_usd == 25.0 and team.eval_enabled is False


async def test_the_raw_key_is_never_stored():
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    await _provision(r)
    blob = repr([await r.hgetall("team_config:system-eval")])
    assert "sk-judge-1" not in blob and "sha256:" in blob


async def test_rerunning_updates_model_and_budget_and_can_rotate_the_key():
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    await _provision(r)
    await _provision(r, model="anthropic:claude-haiku-4-5", budget_usd=40.0, api_key="sk-judge-2")
    store = TeamConfigStore(r)
    team = await store.get_team("system-eval", use_cache=False)
    assert team.allowed_models == ["anthropic:claude-haiku-4-5"] and team.budget_cap_usd == 40.0
    assert await store.team_by_api_key_hash(hash_api_key("sk-judge-2")) is not None


def test_the_budget_is_required_and_the_key_must_come_from_the_environment():
    env = {"PATH": "/usr/bin:/bin"}
    if "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    no_budget = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True, env=env)
    assert no_budget.returncode == 2 and "--budget-usd" in no_budget.stderr
    no_key = subprocess.run(
        [sys.executable, str(SCRIPT), "--budget-usd", "1"], capture_output=True, text=True, env=env
    )
    assert no_key.returncode == 2 and "EVAL_JUDGE_API_KEY" in no_key.stderr
    assert "--api-key" not in SCRIPT.read_text(), "a key on argv would leak via ps and shell history"
