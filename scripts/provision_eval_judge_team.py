#!/usr/bin/env python3
"""
Create or update the `system-eval` team that the online quality judge (Phase 11b)
calls the gateway as. There is deliberately no POST /admin/teams, so this is the
provisioning path.

The key is read from the EVAL_JUDGE_API_KEY environment variable (never argv,
so it stays out of shell history and `ps`); only its hash is stored. The budget
is REQUIRED and has no default: it is the cost ceiling on judge spend, and a
silent default would make that a decision nobody took.

Usage:
    EVAL_JUDGE_API_KEY=sk-... python scripts/provision_eval_judge_team.py \
        --budget-usd 25 --model tier-2-fast [--redis-url redis://...]

Re-running updates the model/budget/caps in place and keeps the same key hash.
The team must be able to call the judge model, so `allowed_models` is exactly [--model].
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.auth import hash_api_key
from app.core.config import TeamConfig, TeamPolicy, get_gateway_settings
from app.core.redis_client import build_redis_client
from app.core.team_store import TeamConfigStore


async def provision(
    redis, *, team_id: str, api_key: str, model: str, budget_usd: float, rpm_cap: int, tpm_cap: int
) -> TeamConfig:
    store = TeamConfigStore(redis)
    team = TeamConfig(
        team_id=team_id,
        api_key_hash=hash_api_key(api_key),
        allowed_models=[model],
        rpm_cap=rpm_cap,
        tpm_cap=tpm_cap,
        budget_cap_usd=budget_usd,
        budget_period="monthly",
        # No content policy on the judge's own traffic; its inputs are already redacted.
        policy=TeamPolicy(pii_redaction=False),
        eval_enabled=False,  # the judge is never scored (and the loop guard enforces it too)
    )
    await store._write_team(team)
    return team


async def main(args) -> int:
    api_key = os.environ.get("EVAL_JUDGE_API_KEY")
    if not api_key:
        print("EVAL_JUDGE_API_KEY is not set", file=sys.stderr)
        return 2
    settings = get_gateway_settings()
    redis = build_redis_client(args.redis_url or settings.redis_url)
    try:
        team = await provision(
            redis,
            team_id=args.team_id or settings.eval_judge_team_id,
            api_key=api_key,
            model=args.model or settings.eval_judge_model,
            budget_usd=args.budget_usd,
            rpm_cap=args.rpm,
            tpm_cap=args.tpm,
        )
        print(
            f"provisioned team {team.team_id!r}: model={team.allowed_models[0]} "
            f"budget=${team.budget_cap_usd:.2f}/month rpm={team.rpm_cap} tpm={team.tpm_cap}"
        )
        return 0
    finally:
        await redis.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--redis-url", default=None)
    parser.add_argument("--team-id", default=None, help="default: EVAL_JUDGE_TEAM_ID / system-eval")
    parser.add_argument("--model", default=None, help="default: EVAL_JUDGE_MODEL")
    parser.add_argument("--budget-usd", type=float, required=True)
    parser.add_argument("--rpm", type=int, default=120)
    parser.add_argument("--tpm", type=int, default=200_000)
    sys.exit(asyncio.run(main(parser.parse_args())))
