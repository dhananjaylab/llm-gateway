"""
Phase 12a admin surface for the shadow mirror (docs/phase12/PHASE12_KICKOFF_SCOPING.md G4/G5).

  GET    /admin/routing/shadow/teams/{team_id}     the team's shadow opt-in
  PATCH  /admin/routing/shadow/teams/{team_id}     opt a team in/out of being mirrored
  GET    /admin/routing/shadow/rules               every route -> candidate rule
  PUT    /admin/routing/shadow/rules/{route}       set/replace a rule (validated, audited)
  DELETE /admin/routing/shadow/rules/{route}       remove a rule (audited)
  GET    /admin/routing/shadow/report/{route}      paired comparison from the `shadow:pairs` stream

A PUT is refused (422) unless the shadow team exists, has its semantic cache OFF and lists the candidate
in its allow-list: those three facts stop a mirror from poisoning the cache or sending prompts to a model
nobody approved. The report holds ids and scores only -- there is no content to read back, by design.
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel

from app.api.admin import require_admin
from app.routing.compare import DEFAULT_DELTA, build_report
from app.routing.shadow import PAIRS_STREAM_KEY
from app.routing.shadow_store import ShadowRule, ShadowRuleIn

router = APIRouter(prefix="/admin/routing/shadow", tags=["admin"])


class ShadowTeamView(BaseModel):
    team_id: str
    shadow_enabled: bool
    gateway_enabled: bool  # SHADOW_ENABLED: a team flag does nothing while this is off


class ShadowTeamPatch(BaseModel):
    shadow_enabled: bool


def _settings():
    from app.core.config import get_gateway_settings

    return get_gateway_settings()


async def _team_or_404(team_id: str, request: Request):
    team = await request.app.state.team_store.get_team(team_id, use_cache=False)
    if team is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"error": {"type": "team_not_found"}})
    return team


def _team_view(team) -> ShadowTeamView:
    return ShadowTeamView(
        team_id=team.team_id,
        shadow_enabled=team.shadow_enabled,
        gateway_enabled=_settings().shadow_enabled,
    )


@router.get("/teams/{team_id}", response_model=ShadowTeamView)
async def get_shadow_team(team_id: str, request: Request, actor: str = Depends(require_admin)):
    return _team_view(await _team_or_404(team_id, request))


@router.patch("/teams/{team_id}", response_model=ShadowTeamView)
async def patch_shadow_team(
    team_id: str, patch: ShadowTeamPatch, request: Request, actor: str = Depends(require_admin)
):
    s = _settings()
    if team_id in (s.shadow_team_id, s.eval_judge_team_id) and patch.shadow_enabled:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error": {"type": "system_team_not_mirrorable"}},
        )
    before = await _team_or_404(team_id, request)
    if before.shadow_enabled == patch.shadow_enabled:
        return _team_view(before)
    after = await request.app.state.team_store.update_team(team_id, {"shadow_enabled": patch.shadow_enabled})
    await request.app.state.audit_log.record(
        actor=actor,
        action="patch_shadow_team",
        team_id=team_id,
        before={"shadow_enabled": before.shadow_enabled},
        after={"shadow_enabled": after.shadow_enabled},
    )
    return _team_view(after)


@router.get("/rules", response_model=list[ShadowRule])
async def list_rules(request: Request, actor: str = Depends(require_admin)):
    return request.app.state.shadow_rules.all()


@router.put("/rules/{route:path}", response_model=ShadowRule)
async def put_rule(route: str, body: ShadowRuleIn, request: Request, actor: str = Depends(require_admin)):
    s = _settings()
    shadow_team = await request.app.state.team_store.get_team(s.shadow_team_id, use_cache=False)

    def refuse(kind: str, msg: str):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, detail={"error": {"type": kind, "message": msg}}
        )

    if shadow_team is None:
        refuse(
            "shadow_team_missing",
            f"team {s.shadow_team_id!r} is not provisioned (scripts/provision_shadow_team.py)",
        )
    if shadow_team.semantic_cache_enabled:
        refuse("shadow_team_cache_on", "the shadow team must have semantic_cache_enabled=false")
    if body.candidate not in shadow_team.allowed_models:
        refuse("candidate_not_allowed", f"{body.candidate!r} is not in the shadow team's allowed_models")
    capped = body
    if body.rate is not None and body.rate > s.shadow_max_rate:
        capped = body.model_copy(update={"rate": s.shadow_max_rate})
    store = request.app.state.shadow_rules
    before = await store.read(route)
    rule = await store.put(route, capped, actor=actor)
    await request.app.state.audit_log.record(
        actor=actor,
        action="put_shadow_rule",
        team_id=f"shadow-rule:{route}",
        before=before.model_dump(mode="json") if before else None,
        after=rule.model_dump(mode="json"),
    )
    return rule


@router.delete("/rules/{route:path}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_rule(route: str, request: Request, actor: str = Depends(require_admin)):
    store = request.app.state.shadow_rules
    before = await store.read(route)
    if before is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"error": {"type": "rule_not_found"}})
    await store.delete(route)
    await request.app.state.audit_log.record(
        actor=actor,
        action="delete_shadow_rule",
        team_id=f"shadow-rule:{route}",
        before=before.model_dump(mode="json"),
        after=None,
    )


class ScorerReportView(BaseModel):
    n: int
    primary_bad_rate: float
    candidate_bad_rate: float
    bad_rate_diff: float
    diff_ci_low: float
    diff_ci_high: float
    primary_ok_candidate_bad: int
    primary_bad_candidate_ok: int
    mcnemar_p: float
    mean_score_diff: float
    verdict: str  # insufficient_data | candidate_worse | candidate_better | no_significant_difference
    pairs_needed_for_delta: int | None


class LatencyRatioView(BaseModel):
    median: float
    p95: float
    n: int


class ShadowReportView(BaseModel):
    route: str
    candidate: str | None
    n_pairs: int
    scorers: dict[str, ScorerReportView]
    latency_ratio: LatencyRatioView | None
    cost_ratio: float | None
    judge_pairs: int
    delta_for_pairs_needed: float
    notes: list[str]


def _pair(fields: dict) -> dict | None:
    try:
        out = {
            "scores_primary": json.loads(fields["scores_primary"]),
            "scores_candidate": json.loads(fields["scores_candidate"]),
            "latency_ms_primary": float(fields["latency_ms_primary"]),
            "latency_ms_candidate": float(fields["latency_ms_candidate"]),
        }
        for k in ("cost_primary", "cost_candidate"):
            if k in fields:
                out[k] = float(fields[k])
        return out
    except (KeyError, ValueError):
        return None


@router.get("/report/{route:path}", response_model=ShadowReportView)
async def report(
    route: str,
    request: Request,
    candidate: str | None = Query(default=None, description="provider:model; default = the route's rule"),
    limit: int = Query(default=2000, ge=1, le=5000),
    delta: float = Query(default=DEFAULT_DELTA, gt=0.0, lt=1.0),
    actor: str = Depends(require_admin),
):
    if candidate is None:
        rule = await request.app.state.shadow_rules.read(route)
        candidate = rule.candidate if rule else None
    raw = await request.app.state.redis.xrevrange(PAIRS_STREAM_KEY, count=5000)
    pairs = []
    for _id, f in raw:
        if f.get("route") != route:
            continue
        if candidate is not None and f.get("rule_candidate") != candidate:
            continue
        p = _pair(f)
        if p is not None:
            pairs.append(p)
        if len(pairs) >= limit:
            break
    return {"route": route, "candidate": candidate, **build_report(pairs, delta=delta)}
