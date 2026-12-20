"""
Phase 11b admin surface for online quality scoring (docs/PHASE11_KICKOFF_SCOPING.md E2/E6).

  GET   /admin/evals/config/{team_id}   current opt-in + sample rate
  PATCH /admin/evals/config/{team_id}   enable/disable, set the team's base sample rate
  GET   /admin/evals                    recent scores from the `eval:results` stream

Same admin-key gate as every /admin route. The stream holds ids and scores
only -- there is no content to read back, by design.
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from app.api.admin import require_admin
from app.quality.service import STREAM_KEY

router = APIRouter(prefix="/admin/evals", tags=["admin"])

# Below this many samples a mean is noise; the response says so rather than hiding it.
MIN_SAMPLES_FOR_MEAN = 20


class EvalConfigView(BaseModel):
    team_id: str
    eval_enabled: bool
    eval_sample_rate: float | None
    effective_sample_rate: float
    gateway_enabled: bool  # EVAL_ONLINE_ENABLED: a team flag does nothing while this is off


class EvalConfigPatch(BaseModel):
    eval_enabled: bool | None = None
    eval_sample_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    clear_sample_rate: bool = False  # explicit way back to "use the gateway default"


class EvalEntry(BaseModel):
    id: str
    ts: float
    team_id: str
    response_id: str
    route: str
    provider: str
    model: str
    reasons: list[str]
    scores: dict[str, float]
    judge_model: str | None = None
    judge_same_provider: bool | None = None


class EvalListView(BaseModel):
    count: int
    entries: list[EvalEntry]
    mean_scores: dict[str, float]
    mean_scores_reliable: bool
    min_samples_for_mean: int = MIN_SAMPLES_FOR_MEAN


def _view(team, request: Request) -> EvalConfigView:
    from app.core.config import get_gateway_settings

    s = get_gateway_settings()
    rate = s.eval_base_sample_rate if team.eval_sample_rate is None else team.eval_sample_rate
    return EvalConfigView(
        team_id=team.team_id,
        eval_enabled=team.eval_enabled,
        eval_sample_rate=team.eval_sample_rate,
        effective_sample_rate=rate,
        gateway_enabled=s.eval_online_enabled,
    )


async def _team_or_404(team_id: str, request: Request):
    team = await request.app.state.team_store.get_team(team_id, use_cache=False)
    if team is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"error": {"type": "team_not_found"}})
    return team


@router.get("/config/{team_id}", response_model=EvalConfigView)
async def get_eval_config(team_id: str, request: Request, actor: str = Depends(require_admin)):
    return _view(await _team_or_404(team_id, request), request)


@router.patch("/config/{team_id}", response_model=EvalConfigView)
async def patch_eval_config(
    team_id: str, patch: EvalConfigPatch, request: Request, actor: str = Depends(require_admin)
):
    before = await _team_or_404(team_id, request)
    changes: dict = {}
    if patch.eval_enabled is not None:
        changes["eval_enabled"] = patch.eval_enabled
    if patch.clear_sample_rate:
        changes["eval_sample_rate"] = None
    elif patch.eval_sample_rate is not None:
        changes["eval_sample_rate"] = patch.eval_sample_rate
    if not changes:
        return _view(before, request)
    after = await request.app.state.team_store.update_team(team_id, changes)
    await request.app.state.audit_log.record(
        actor=actor,
        action="patch_eval_config",
        team_id=team_id,
        before={"eval_enabled": before.eval_enabled, "eval_sample_rate": before.eval_sample_rate},
        after={"eval_enabled": after.eval_enabled, "eval_sample_rate": after.eval_sample_rate},
    )
    return _view(after, request)


def _parse(entry_id: str, f: dict) -> EvalEntry:
    return EvalEntry(
        id=entry_id,
        ts=float(f.get("ts", 0)),
        team_id=f.get("team_id", ""),
        response_id=f.get("response_id", ""),
        route=f.get("route", ""),
        provider=f.get("provider", ""),
        model=f.get("model", ""),
        reasons=[r for r in f.get("reasons", "").split(",") if r],
        scores={k: float(v) for k, v in json.loads(f.get("scores", "{}")).items()},
        judge_model=f.get("judge_model"),
        judge_same_provider=(f["judge_same_provider"] == "1") if "judge_same_provider" in f else None,
    )


@router.get("", response_model=EvalListView)
async def list_evals(
    request: Request,
    team_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=1000),
    actor: str = Depends(require_admin),
):
    # Newest first. When filtering by team we over-read and filter client-side:
    # the stream is capped, so this is bounded, and avoids a per-team index.
    raw = await request.app.state.redis.xrevrange(STREAM_KEY, count=limit if team_id is None else 5000)
    entries = []
    for entry_id, fields in raw:
        if team_id is not None and fields.get("team_id") != team_id:
            continue
        entries.append(_parse(entry_id, fields))
        if len(entries) >= limit:
            break
    sums: dict[str, list[float]] = {}
    for e in entries:
        for k, v in e.scores.items():
            sums.setdefault(k, []).append(v)
    return EvalListView(
        count=len(entries),
        entries=entries,
        mean_scores={k: round(sum(v) / len(v), 4) for k, v in sums.items()},
        mean_scores_reliable=len(entries) >= MIN_SAMPLES_FOR_MEAN,
    )
