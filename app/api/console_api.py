"""
Phase 13b: what the signed-in console reads. Everything here is a GET.

Each route calls the same function the admin API uses, so a screen and a script see the same figures.
The list is explicit: a new admin route is not visible to the console until it is added here.

  operator and team lead (a lead only for their own teams):
    /console/api/teams, /teams/{team}, /limits/{team}, /budgets/{team}, /cache/stats/{team},
    /audit, /metrics, /metrics/{name}
  operator only:
    /meta, /tiers, /pricing, /health, /circuits, /orgs, /routing/..., /evals...
"""

from __future__ import annotations

import logging
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel

from app.api import admin, admin_canary, admin_directory, admin_quality, admin_routing
from app.api.console_session import (
    _error,
    check_team_access,
    current_session,
    require_operator,
    team_reader,
)
from app.console_auth.principal import OPERATOR, is_team_id
from app.console_auth.sessions import Session
from app.core.config import get_gateway_settings
from app.observability.console_queries import QUERIES, RANGES, TrendsUnavailable, run_query
from app.routing.canary_store import Canary
from app.routing.compare import DEFAULT_DELTA
from app.routing.shadow_store import ShadowRule

logger = logging.getLogger("gateway.console")

router = APIRouter(prefix="/console/api", tags=["console"])
operator = APIRouter(prefix="/console/api", tags=["console"], dependencies=[Depends(require_operator)])

# Audit entries about one team. Other actions (tiers, pricing, orgs, canaries) store their own subject in
# `team_id`, which could coincide with a team's name, so a lead is shown these actions only.
TEAM_AUDIT_ACTIONS = frozenset(
    {"patch_limits", "patch_budget", "purge_cache", "patch_shadow_team", "patch_eval_config"}
)
_AUDIT_SCAN = 5000  # the stream is capped at about this many entries


def _actor(session: Session) -> str:
    return f"console:{session.sub}"


# -- teams ---------------------------------------------------------------


@router.get("/teams", response_model=list[admin_directory.TeamView])
async def teams(request: Request, session: Session = Depends(current_session)):
    every = await admin_directory.list_teams(request, actor=_actor(session))
    if session.role == OPERATOR:
        return every
    return [team for team in every if team.team_id in session.teams]


@router.get("/teams/{team_id}", response_model=admin_directory.TeamView)
async def team(team_id: str, request: Request, session: Session = Depends(team_reader)):
    return await admin_directory.get_team(team_id, request, actor=_actor(session))


@router.get("/limits/{team_id}", response_model=admin.TeamLimitsView)
async def limits(team_id: str, request: Request, session: Session = Depends(team_reader)):
    return await admin.get_limits(team_id, request, actor=_actor(session))


@router.get("/budgets/{team_id}", response_model=admin.TeamBudgetView)
async def budget(team_id: str, request: Request, session: Session = Depends(team_reader)):
    return await admin.get_budget(team_id, request, actor=_actor(session))


@router.get("/cache/stats/{team_id}", response_model=admin.CacheStatsView)
async def cache_stats(team_id: str, request: Request, session: Session = Depends(team_reader)):
    return await admin.get_cache_stats(team_id, request, actor=_actor(session))


@router.get("/audit", response_model=list[admin.AuditEntryView])
async def audit(
    request: Request,
    limit: int = Query(default=50, ge=1, le=500),
    session: Session = Depends(current_session),
):
    log = request.app.state.audit_log
    if session.role == OPERATOR:
        return await log.recent(limit=limit)
    entries = await log.recent(limit=_AUDIT_SCAN)
    own = [e for e in entries if e["action"] in TEAM_AUDIT_ACTIONS and e["team_id"] in session.teams]
    return own[:limit]


# -- trends --------------------------------------------------------------


class MetricInfo(BaseModel):
    name: str
    unit: str
    by_team: bool


class Series(BaseModel):
    labels: dict[str, str]
    points: list[tuple[float, float | None]]


class MetricResult(BaseModel):
    name: str
    unit: str
    range: str
    step_seconds: int
    series: list[Series]


@router.get("/metrics", response_model=list[MetricInfo])
async def metric_names(session: Session = Depends(current_session)):
    return [
        MetricInfo(name=name, unit=q.unit, by_team=q.team_scoped)
        for name, q in QUERIES.items()
        if session.role == OPERATOR or q.team_scoped
    ]


@router.get("/metrics/{name}", response_model=MetricResult)
async def metric(
    name: str,
    request: Request,
    range_name: Literal["1h", "6h", "24h", "7d", "30d"] = Query(default="24h", alias="range"),
    team_id: str | None = Query(default=None, alias="team"),
    session: Session = Depends(current_session),
):
    query = QUERIES.get(name)
    if query is None:
        raise _error(status.HTTP_404_NOT_FOUND, "unknown_metric", "There is no query with that name.")
    if session.role != OPERATOR and not query.team_scoped:
        raise _error(status.HTTP_403_FORBIDDEN, "operator_only", "This needs the operator role.")

    team_ids: list[str] | None = None  # every team
    if team_id is not None:
        if not query.team_scoped:
            raise _error(status.HTTP_422_UNPROCESSABLE_CONTENT, "no_team_filter", "Not a per-team query.")
        check_team_access(session, team_id)
        if not is_team_id(team_id):
            raise _error(status.HTTP_422_UNPROCESSABLE_CONTENT, "bad_team_id", "Not a team id.")
        team_ids = [team_id]
    elif session.role != OPERATOR and query.team_scoped:
        team_ids = session.teams

    result = MetricResult(
        name=name, unit=query.unit, range=range_name, step_seconds=RANGES[range_name][1], series=[]
    )
    if team_ids == []:
        return result  # a lead with no team: nothing to ask for
    base_url = get_gateway_settings().console_prometheus_url
    if not base_url:
        raise _error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "trends_not_configured",
            "Set CONSOLE_PROMETHEUS_URL to show trends.",
        )
    try:
        found = await run_query(request.app.state.console_http, base_url, name, range_name, team_ids)
        result.series = [Series.model_validate(series) for series in found]
    except TrendsUnavailable as exc:
        logger.warning("trend query %s failed: %s", name, exc)
        raise _error(
            status.HTTP_502_BAD_GATEWAY, "trends_unavailable", "Prometheus could not answer."
        ) from None
    return result


# -- operator only -------------------------------------------------------


@operator.get("/meta", response_model=admin_directory.MetaView)
async def meta(request: Request):
    return await admin_directory.get_meta(request, actor="console")


@operator.get("/tiers", response_model=list[str])
async def tiers(request: Request):
    return await admin.list_tiers(request, actor="console")


@operator.get("/tiers/{tier_name}", response_model=admin.TierView)
async def tier(tier_name: str, request: Request):
    return await admin.get_tier(tier_name, request, actor="console")


@operator.get("/pricing", response_model=list[str])
async def pricing(request: Request):
    return await admin.list_pricing(request, actor="console")


@operator.get("/pricing/{model_key}", response_model=admin.PricingView)
async def price(model_key: str, request: Request):
    return await admin.get_pricing(model_key, request, actor="console")


@operator.get("/health", response_model=list[admin.HealthStatusView])
async def health(request: Request):
    return await admin.get_health(request, actor="console")


@operator.get("/circuits", response_model=list[admin.CircuitStatusView])
async def circuits(request: Request):
    return await admin.get_circuits(request, actor="console")


@operator.get("/orgs", response_model=list[admin_directory.OrgSummaryView])
async def orgs(request: Request):
    return await admin_directory.list_orgs(request, actor="console")


@operator.get("/orgs/{org_id}", response_model=admin.OrgView)
async def org(org_id: str, request: Request):
    return await admin.get_org(org_id, request, actor="console")


@operator.get("/routing/canaries", response_model=list[Canary])
async def canaries(request: Request):
    return await admin_canary.list_canaries(request, actor="console")


@operator.get("/routing/canaries/{route:path}", response_model=admin_canary.CanaryDetailView)
async def canary(route: str, request: Request):
    return await admin_canary.get_canary(route, request, actor="console")


@operator.get("/routing/shadow/rules", response_model=list[ShadowRule])
async def shadow_rules(request: Request):
    return await admin_routing.list_rules(request, actor="console")


@operator.get("/routing/shadow/teams/{team_id}", response_model=admin_routing.ShadowTeamView)
async def shadow_team(team_id: str, request: Request):
    return await admin_routing.get_shadow_team(team_id, request, actor="console")


@operator.get("/routing/shadow/report/{route:path}", response_model=admin_routing.ShadowReportView)
async def shadow_report(
    route: str,
    request: Request,
    candidate: str | None = None,
    limit: int = Query(default=2000, ge=1, le=5000),
    delta: float = Query(default=DEFAULT_DELTA, gt=0.0, lt=1.0),
):
    return await admin_routing.report(
        route, request, candidate=candidate, limit=limit, delta=delta, actor="console"
    )


@operator.get("/evals", response_model=admin_quality.EvalListView)
async def evals(request: Request, team_id: str | None = None, limit: int = Query(default=100, ge=1, le=1000)):
    return await admin_quality.list_evals(request, team_id=team_id, limit=limit, actor="console")


@operator.get("/evals/config/{team_id}", response_model=admin_quality.EvalConfigView)
async def eval_config(team_id: str, request: Request):
    return await admin_quality.get_eval_config(team_id, request, actor="console")


@operator.get("/evals/calibration", response_model=admin_quality.CalibrationView)
async def calibration(request: Request):
    return await admin_quality.get_calibration(request, actor="console")
