"""
Phase 13a: read-only directory endpoints the admin console needs.

  GET /admin/teams             every team, without secrets
  GET /admin/teams/{team_id}   one team
  GET /admin/orgs              every org
  GET /admin/meta              the gateway settings the console has to know to draw itself

Everything here is a read. Views are built field by field from an explicit list, never by dumping
TeamConfig, so a field added to TeamConfig later (a new secret, say) does not show up here by accident.
`api_key_hash` and the team's `system_prompt_prefix` are deliberately not returned.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from app.api.admin import require_admin
from app.core.config import TeamConfig, get_gateway_settings
from app.providers.registry import UnknownProviderError, resolve_model
from app.routing.canary_store import CanaryTriggers

router = APIRouter(prefix="/admin", tags=["admin"])

_PROVIDER_NAMES = ("openai", "anthropic", "gemini", "ollama")


class TeamView(BaseModel):
    team_id: str
    org_id: str
    priority_tier: str
    allowed_models: list[str]
    pii_redaction: bool
    semantic_cache_enabled: bool
    eval_enabled: bool
    eval_sample_rate: float | None
    shadow_enabled: bool
    rpm_cap: int
    tpm_cap: int
    budget_cap_usd: float
    budget_period: str


class OrgSummaryView(BaseModel):
    org_id: str
    rpm_cap: int
    tpm_cap: int
    budget_cap_usd: float
    budget_period: str


class CanaryMeta(BaseModel):
    enabled: bool
    max_weight: float
    start_weight: float
    default_triggers: CanaryTriggers


class ShadowMeta(BaseModel):
    enabled: bool
    default_rate: float
    max_rate: float
    team_id: str


class EvalMeta(BaseModel):
    online_enabled: bool
    judge_enabled: bool
    base_sample_rate: float
    boost_sample_rate: float


class MetaView(BaseModel):
    version: str
    providers: list[str]  # providers this gateway has an adapter for
    cache_enabled: bool
    budget_warn_fraction: float
    metrics_enabled: bool
    health_check_enabled: bool
    grafana_url: str | None
    canary: CanaryMeta
    shadow: ShadowMeta
    eval: EvalMeta


def _team_view(team: TeamConfig) -> TeamView:
    return TeamView(
        team_id=team.team_id,
        org_id=team.org_id,
        priority_tier=team.priority_tier,
        allowed_models=team.allowed_models,
        pii_redaction=team.policy.pii_redaction,
        semantic_cache_enabled=team.semantic_cache_enabled,
        eval_enabled=team.eval_enabled,
        eval_sample_rate=team.eval_sample_rate,
        shadow_enabled=team.shadow_enabled,
        rpm_cap=team.rpm_cap,
        tpm_cap=team.tpm_cap,
        budget_cap_usd=team.budget_cap_usd,
        budget_period=team.budget_period,
    )


def _configured_providers() -> list[str]:
    out = []
    for name in _PROVIDER_NAMES:
        try:
            resolve_model(f"{name}:probe")  # only looks the adapter up; nothing is called
        except UnknownProviderError:
            continue
        out.append(name)
    return out


@router.get("/teams", response_model=list[TeamView])
async def list_teams(request: Request, actor: str = Depends(require_admin)) -> list[TeamView]:
    store = request.app.state.team_store
    views = []
    for team_id in await store.all_team_ids():
        team = await store.get_team(team_id, use_cache=False)
        if team is not None:  # an index entry whose record is gone is skipped, not an error
            views.append(_team_view(team))
    return views


@router.get("/teams/{team_id}", response_model=TeamView)
async def get_team(team_id: str, request: Request, actor: str = Depends(require_admin)) -> TeamView:
    team = await request.app.state.team_store.get_team(team_id, use_cache=False)
    if team is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"error": {"type": "team_not_found"}})
    return _team_view(team)


@router.get("/orgs", response_model=list[OrgSummaryView])
async def list_orgs(request: Request, actor: str = Depends(require_admin)) -> list[OrgSummaryView]:
    store = request.app.state.org_store
    views = []
    for org_id in await store.all_org_ids():
        org = await store.get_org(org_id, use_cache=False)
        if org is not None:
            views.append(OrgSummaryView(**org.model_dump(include=set(OrgSummaryView.model_fields))))
    return views


@router.get("/meta", response_model=MetaView)
async def get_meta(request: Request, actor: str = Depends(require_admin)) -> MetaView:
    s = get_gateway_settings()
    return MetaView(
        version=request.app.version,
        providers=_configured_providers(),
        cache_enabled=s.cache_enabled,
        budget_warn_fraction=s.budget_warn_fraction,
        metrics_enabled=s.metrics_enabled,
        health_check_enabled=s.health_check_enabled,
        grafana_url=s.grafana_url,
        canary=CanaryMeta(
            enabled=s.routing_canary_enabled,
            max_weight=s.routing_canary_max_weight,
            start_weight=s.routing_canary_start_weight,
            default_triggers=CanaryTriggers(),
        ),
        shadow=ShadowMeta(
            enabled=s.shadow_enabled,
            default_rate=s.shadow_default_rate,
            max_rate=s.shadow_max_rate,
            team_id=s.shadow_team_id,
        ),
        eval=EvalMeta(
            online_enabled=s.eval_online_enabled,
            judge_enabled=s.eval_judge_enabled,
            base_sample_rate=s.eval_base_sample_rate,
            boost_sample_rate=s.eval_boost_sample_rate,
        ),
    )
