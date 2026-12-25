#!/usr/bin/env python3
"""
Create or update the `system-shadow` team that the shadow mirror (Phase 12a) calls the gateway as.

The key is read from SHADOW_API_KEY (never argv); only its hash is stored. The budget is REQUIRED with no
default: it is the cost ceiling on mirrored traffic. `allowed_models` is exactly the --model values, which are
the only candidates that can ever receive mirrored prompts. The semantic cache is OFF for this team so a
mirrored call can neither read from nor write to the shared cache.

Usage:
    SHADOW_API_KEY=sk-... python scripts/provision_shadow_team.py \
        --budget-usd 50 --model openai:gpt-5.4 [--model anthropic:claude-sonnet-5-5] [--redis-url redis://...]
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
    redis, *, team_id: str, api_key: str, models: list[str], budget_usd: float, rpm_cap: int, tpm_cap: int
) -> TeamConfig:
    store = TeamConfigStore(redis)
    team = TeamConfig(
        team_id=team_id,
        api_key_hash=hash_api_key(api_key),
        allowed_models=list(models),
        rpm_cap=rpm_cap,
        tpm_cap=tpm_cap,
        budget_cap_usd=budget_usd,
        budget_period="monthly",
        # Inputs were already redacted by the originating team's policy and the mirror's own redaction.
        policy=TeamPolicy(pii_redaction=False),
        semantic_cache_enabled=False,  # a mirrored call must never touch the shared cache
        eval_enabled=False,
        shadow_enabled=False,  # the shadow team is never mirrored (loop guard)
    )
    await store._write_team(team)
    return team


async def main(args) -> int:
    api_key = os.environ.get("SHADOW_API_KEY")
    if not api_key:
        print("SHADOW_API_KEY is not set", file=sys.stderr)
        return 2
    settings = get_gateway_settings()
    redis = build_redis_client(args.redis_url or settings.redis_url)
    try:
        team = await provision(
            redis,
            team_id=args.team_id or settings.shadow_team_id,
            api_key=api_key,
            models=args.model,
            budget_usd=args.budget_usd,
            rpm_cap=args.rpm,
            tpm_cap=args.tpm,
        )
        print(
            f"provisioned team {team.team_id!r}: models={team.allowed_models} "
            f"budget=${team.budget_cap_usd:.2f}/month rpm={team.rpm_cap} tpm={team.tpm_cap} cache=off"
        )
        return 0
    finally:
        await redis.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--redis-url", default=None)
    parser.add_argument("--team-id", default=None, help="default: SHADOW_TEAM_ID / system-shadow")
    parser.add_argument(
        "--model", action="append", required=True, help="candidate provider:model (repeatable)"
    )
    parser.add_argument("--budget-usd", type=float, required=True)
    parser.add_argument("--rpm", type=int, default=60)
    parser.add_argument("--tpm", type=int, default=200_000)
    sys.exit(asyncio.run(main(parser.parse_args())))
