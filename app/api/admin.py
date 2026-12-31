"""
Admin API (TRD Phase 2 build task: "/admin/limits/{team} and
/admin/budgets/{team} (GET current state, PATCH new caps) and
/admin/audit... Every write hot-reloads the in-memory routing table
without a restart").

Auth: every /admin/* route requires `X-Gateway-Admin-Key`, a single
elevated secret distinct from any team key (Document 05, "Auth model").
Document 03's App Flow doc describes admin auth as "required in addition
to (not instead of) normal request validation for read routes that also
accept a team key" — Phase 2 takes the simpler, unambiguous reading of
that: every /admin/* route (read and write) requires ONLY the admin key,
never a team key. No admin route in this phase accepts a team key at all,
so there is nothing to layer the admin check "in addition to" — this is
flagged explicitly as an interpretation, not left silently ambiguous.

Team provisioning (creating a brand-new team) is deliberately NOT part of
this API — PATCH only ever updates an *existing* team's limits/budget and
404s otherwise. Provisioning is a distinct, out-of-scope-for-Phase-2
operation (see scripts/hash_api_key.py + scripts/seed_teams.py for the
current manual path); wiring a POST /admin/teams is a natural, small
Phase 5/6 addition once the demo-team-seeding story in Phase 5 needs it.

Phase 3 addition: GET /admin/health and GET /admin/circuits, read-only,
same admin-key gate as everything else here. Not spelled out in Document
03's Phase 3 surface inventory (that document only lists /admin/limits,
/admin/budgets, /admin/audit) — added on top per explicit developer
sign-off ahead of Phase 4's Grafana Operations dashboard, so Phase 3's
own done criteria ("a simulated provider outage results in the client
receiving 200 from the fallback, end-to-end") can be verified by hand
without waiting for Phase 4. Both endpoints report on every provider-model
pair reachable from config/tiers.yaml's chains (deduplicated,
unconfigured providers silently skipped — see
app/providers/registry.py::all_configured_provider_models), not on
whatever a client happened to request recently, so an admin can see a
provider's state even if nothing has called it yet this process lifetime.

Phase 9b addition: the semantic-cache admin surface
(docs/PHASE9B_KICKOFF_SCOPING.md Sec 7). No new route for the team-level
toggle itself -- `TeamLimitsPatch` gained one optional field,
`semantic_cache_enabled`, which already round-trips through the existing
PATCH /admin/limits/{team_id} below via TeamConfigStore.update_team()'s
generic model_copy(update=patch) (see app/core/config.py's own note on
why this field is top-level, not nested under `policy`). What IS new:
GET /admin/cache/stats/{team_id} (read-only visibility) and
POST /admin/cache/purge/{team_id} (the incident-response path -- "ship
rollback fast if something breaks").
"""

from __future__ import annotations

import hmac
import logging

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.core.config import get_gateway_settings
from app.providers.registry import UnknownProviderError, all_configured_provider_models, resolve_model

logger = logging.getLogger("gateway.admin")

router = APIRouter(prefix="/admin", tags=["admin"])


async def require_admin(
    x_gateway_admin_key: str | None = Header(default=None, alias="X-Gateway-Admin-Key"),
) -> str:
    """
    Dependency for every /admin/* route. Returns the resolved actor
    identity for the audit log. Phase 2 has exactly one shared admin
    secret, so the actor is the literal string "admin"; per-admin
    keys/SSO in a later phase would resolve a real principal here instead
    without changing any route's signature.
    """
    expected = get_gateway_settings().gateway_admin_key
    # A missing header is the same 401 as a wrong one (not FastAPI's 422, which describes the header to
    # whoever is probing). compare_digest takes as long for a near miss as for a wild guess; Starlette
    # decodes header bytes as latin-1, so encoding it back gives exactly what the client sent.
    if (
        not expected
        or not x_gateway_admin_key
        or not hmac.compare_digest(x_gateway_admin_key.encode("latin-1"), expected.encode("utf-8"))
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "error": {
                    "type": "invalid_admin_key",
                    "message": "Unknown or invalid X-Gateway-Admin-Key.",
                }
            },
        )
    return "admin"


# -- limits ----------------------------------------------------------------


class TeamLimitsView(BaseModel):
    team_id: str
    rpm_cap: int
    tpm_cap: int
    remaining_rpm: int
    remaining_tpm: int
    # Phase 9b: surfaced here (not a separate view) because it's PATCHable
    # through this same route -- see TeamLimitsPatch below.
    semantic_cache_enabled: bool


class TeamLimitsPatch(BaseModel):
    rpm_cap: int | None = Field(default=None, gt=0)
    tpm_cap: int | None = Field(default=None, gt=0)
    # Phase 9b: docs/PHASE9B_KICKOFF_SCOPING.md Sec 5.1/7. Round-trips
    # through update_team()'s existing generic model_copy(update=patch)
    # for free because TeamConfig.semantic_cache_enabled is a top-level
    # field, not nested under `policy`.
    semantic_cache_enabled: bool | None = Field(default=None)


async def _limits_view(team_id: str, team, request: Request) -> TeamLimitsView:
    peek = await request.app.state.rate_limiter.peek(team)
    return TeamLimitsView(
        team_id=team_id,
        rpm_cap=team.rpm_cap,
        tpm_cap=team.tpm_cap,
        remaining_rpm=peek.remaining_rpm or 0,
        remaining_tpm=peek.remaining_tpm or 0,
        semantic_cache_enabled=team.semantic_cache_enabled,
    )


@router.get("/limits/{team_id}", response_model=TeamLimitsView)
async def get_limits(team_id: str, request: Request, actor: str = Depends(require_admin)) -> TeamLimitsView:
    team = await request.app.state.team_store.get_team(team_id)
    if team is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"error": {"type": "team_not_found"}})
    return await _limits_view(team_id, team, request)


@router.patch("/limits/{team_id}", response_model=TeamLimitsView)
async def patch_limits(
    team_id: str, patch: TeamLimitsPatch, request: Request, actor: str = Depends(require_admin)
) -> TeamLimitsView:
    store = request.app.state.team_store
    before = await store.get_team(team_id)
    if before is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"error": {"type": "team_not_found"}})

    changes = patch.model_dump(exclude_none=True)
    if not changes:
        return await _limits_view(team_id, before, request)

    try:
        after = await store.update_team(team_id, changes)
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"error": {"type": "team_not_found"}}) from exc

    await request.app.state.audit_log.record(
        actor=actor,
        action="patch_limits",
        team_id=team_id,
        before={
            "rpm_cap": before.rpm_cap,
            "tpm_cap": before.tpm_cap,
            "semantic_cache_enabled": before.semantic_cache_enabled,
        },
        after={
            "rpm_cap": after.rpm_cap,
            "tpm_cap": after.tpm_cap,
            "semantic_cache_enabled": after.semantic_cache_enabled,
        },
    )

    return await _limits_view(team_id, after, request)


# -- budgets -----------------------------------------------------------------


class TeamBudgetView(BaseModel):
    team_id: str
    budget_cap_usd: float
    budget_period: str
    spend_usd: float
    period_label: str


class TeamBudgetPatch(BaseModel):
    budget_cap_usd: float | None = Field(default=None, gt=0)


async def _budget_view(team_id: str, team, request: Request) -> TeamBudgetView:
    decision = await request.app.state.budget_enforcer.precheck(team)
    return TeamBudgetView(
        team_id=team_id,
        budget_cap_usd=decision.cap_usd,
        budget_period=team.budget_period,
        spend_usd=decision.spend_usd,
        period_label=decision.period,
    )


@router.get("/budgets/{team_id}", response_model=TeamBudgetView)
async def get_budget(team_id: str, request: Request, actor: str = Depends(require_admin)) -> TeamBudgetView:
    team = await request.app.state.team_store.get_team(team_id)
    if team is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"error": {"type": "team_not_found"}})
    return await _budget_view(team_id, team, request)


@router.patch("/budgets/{team_id}", response_model=TeamBudgetView)
async def patch_budget(
    team_id: str, patch: TeamBudgetPatch, request: Request, actor: str = Depends(require_admin)
) -> TeamBudgetView:
    store = request.app.state.team_store
    before = await store.get_team(team_id)
    if before is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"error": {"type": "team_not_found"}})

    changes = patch.model_dump(exclude_none=True)
    if not changes:
        return await _budget_view(team_id, before, request)

    try:
        after = await store.update_team(team_id, changes)
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"error": {"type": "team_not_found"}}) from exc

    await request.app.state.audit_log.record(
        actor=actor,
        action="patch_budget",
        team_id=team_id,
        before={"budget_cap_usd": before.budget_cap_usd},
        after={"budget_cap_usd": after.budget_cap_usd},
    )

    return await _budget_view(team_id, after, request)


# -- audit ---------------------------------------------------------------


class AuditEntryView(BaseModel):
    id: str
    actor: str | None
    action: str | None
    team_id: str | None
    before: dict | None
    after: dict | None
    ts: float


@router.get("/audit", response_model=list[AuditEntryView])
async def get_audit(
    request: Request, limit: int = 50, actor: str = Depends(require_admin)
) -> list[AuditEntryView]:
    entries = await request.app.state.audit_log.recent(limit=limit)
    return [AuditEntryView(**e) for e in entries]


# -- Phase 8: orgs (Option A, org-level quotas only) -------------------------
#
# One combined GET/PATCH per org rather than mirroring team's split
# /limits + /budgets pair — a deliberate simplification for this phase's
# smaller surface (docs/PHASE8_KICKOFF_SCOPING.md §6/§8), flagged
# explicitly rather than silently diverging from the team pattern. The
# underlying mechanics (Redis-backed hot-reload via OrgConfigStore, audit
# logging) mirror the team path exactly; only the URL/view shape is
# combined.


class OrgView(BaseModel):
    org_id: str
    rpm_cap: int
    tpm_cap: int
    remaining_rpm: int
    remaining_tpm: int
    budget_cap_usd: float
    budget_period: str
    spend_usd: float
    period_label: str


class OrgPatch(BaseModel):
    rpm_cap: int | None = Field(default=None, gt=0)
    tpm_cap: int | None = Field(default=None, gt=0)
    budget_cap_usd: float | None = Field(default=None, gt=0)


async def _org_view(org_id: str, org, request: Request) -> OrgView:
    rl_peek = await request.app.state.rate_limiter.peek_org(org)
    budget_decision = await request.app.state.budget_enforcer.precheck_org(org)
    return OrgView(
        org_id=org_id,
        rpm_cap=org.rpm_cap,
        tpm_cap=org.tpm_cap,
        remaining_rpm=rl_peek.remaining_rpm or 0,
        remaining_tpm=rl_peek.remaining_tpm or 0,
        budget_cap_usd=budget_decision.cap_usd,
        budget_period=org.budget_period,
        spend_usd=budget_decision.spend_usd,
        period_label=budget_decision.period,
    )


@router.get("/orgs/{org_id}", response_model=OrgView)
async def get_org(org_id: str, request: Request, actor: str = Depends(require_admin)) -> OrgView:
    org = await request.app.state.org_store.get_org(org_id)
    if org is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"error": {"type": "org_not_found"}})
    return await _org_view(org_id, org, request)


@router.patch("/orgs/{org_id}", response_model=OrgView)
async def patch_org(
    org_id: str, patch: OrgPatch, request: Request, actor: str = Depends(require_admin)
) -> OrgView:
    store = request.app.state.org_store
    before = await store.get_org(org_id)
    if before is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"error": {"type": "org_not_found"}})

    changes = patch.model_dump(exclude_none=True)
    if not changes:
        return await _org_view(org_id, before, request)

    try:
        after = await store.update_org(org_id, changes)
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"error": {"type": "org_not_found"}}) from exc

    await request.app.state.audit_log.record(
        actor=actor,
        action="patch_org",
        team_id=org_id,  # AuditLog's schema is (actor, action, team_id, before, after) — reused
        # as-is for an org_id rather than adding a parallel org_id column;
        # /admin/audit entries are already disambiguated by `action`
        # ("patch_org" vs "patch_limits"/"patch_budget"), so this stays a
        # single, consistent audit trail rather than a second one.
        before={
            "rpm_cap": before.rpm_cap,
            "tpm_cap": before.tpm_cap,
            "budget_cap_usd": before.budget_cap_usd,
        },
        after={"rpm_cap": after.rpm_cap, "tpm_cap": after.tpm_cap, "budget_cap_usd": after.budget_cap_usd},
    )

    return await _org_view(org_id, after, request)


# -- Phase 9a: tiers + pricing hot-reload -----------------------------------
#
# Same "PATCH only mutates an existing row" contract as every other config
# surface above: adding a brand-new tier or model_key still needs a
# config/tiers.yaml or config/pricing.yaml edit + a fresh Redis. See
# app/core/tiers_store.py / pricing_store.py for the RCU hot-reload
# mechanics these routes trigger — the interesting design decisions live
# there, not here; these routes are deliberately the same shape as
# /admin/limits, /admin/budgets, /admin/orgs.


class TierView(BaseModel):
    tier_name: str
    chain: list[str]


class TierPatch(BaseModel):
    chain: list[str] = Field(..., min_length=1)


@router.get("/tiers", response_model=list[str])
async def list_tiers(request: Request, actor: str = Depends(require_admin)) -> list[str]:
    return await request.app.state.tiers_store.all_tier_names()


@router.get("/tiers/{tier_name}", response_model=TierView)
async def get_tier(tier_name: str, request: Request, actor: str = Depends(require_admin)) -> TierView:
    chain = request.app.state.tiers_config.chain_for(tier_name)
    if chain is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"error": {"type": "tier_not_found"}})
    return TierView(tier_name=tier_name, chain=chain)


def _is_priced(pricing: dict, provider: str, model: str) -> bool:
    """True if this model would be billed at a real rate. Same longest-prefix table billing reads, but a
    name has to match exactly or continue with "-" (a dated snapshot), so "gpt-5.6-solx" is not taken for
    "gpt-5.6-sol". A "provider:" row (Ollama) covers every model of that provider."""
    prefix = f"{provider}:"
    wanted = model.lower()
    for key in pricing:
        if key.startswith(prefix):
            name = key[len(prefix) :].lower()
            if not name or wanted == name or wanted.startswith(f"{name}-"):
                return True
    return False


def _check_new_links(chain: list[str], current: list[str], pricing: dict) -> None:
    """Refuse links the gateway could not serve or could not bill. Only links being ADDED are checked, so
    a chain can still be reordered or trimmed when one of its existing providers has no API key."""
    unknown: list[str] = []
    unpriced: list[str] = []
    for link in dict.fromkeys(chain):
        if link in current:
            continue
        try:
            resolve_model(link)
        except UnknownProviderError:
            unknown.append(link)
            continue
        provider, _, model = link.partition(":")
        if not _is_priced(pricing, provider, model):
            unpriced.append(link)
    for kind, links, why in (
        ("unknown_model_id", unknown, "not a <provider>:<model> id of a configured provider"),
        ("unpriced_model", unpriced, "no pricing entry, so its spend would not count against budgets"),
    ):
        if links:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={"error": {"type": kind, "message": f"{', '.join(links)}: {why}", "links": links}},
            )


@router.patch("/tiers/{tier_name}", response_model=TierView)
async def patch_tier(
    tier_name: str, patch: TierPatch, request: Request, actor: str = Depends(require_admin)
) -> TierView:
    tiers_config = request.app.state.tiers_config
    before = tiers_config.chain_for(tier_name)
    if before is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"error": {"type": "tier_not_found"}})
    _check_new_links(patch.chain, before, request.app.state.pricing)

    try:
        after = await request.app.state.tiers_store.update_tier(tier_name, patch.chain)
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"error": {"type": "tier_not_found"}}) from exc

    await request.app.state.audit_log.record(
        actor=actor,
        action="patch_tier",
        team_id=tier_name,  # AuditLog's schema is (actor, action, team_id, before, after) — reused
        # for a tier_name here, same precedent as /admin/orgs reusing it for
        # an org_id (see patch_org above); /admin/audit entries are already
        # disambiguated by `action`.
        before={"chain": before},
        after={"chain": after},
    )
    return TierView(tier_name=tier_name, chain=after)


class PricingView(BaseModel):
    model_key: str
    input_per_million: float
    output_per_million: float
    cache_read_per_million: float | None = None
    cache_write_per_million: float | None = None


class PricingPatch(BaseModel):
    """Omit a field to leave it alone. Send a cache rate as null to remove it (the model then bills no
    separate cache rate); a null input or output rate is ignored, since every row needs both."""

    input_per_million: float | None = Field(default=None, ge=0)
    output_per_million: float | None = Field(default=None, ge=0)
    cache_read_per_million: float | None = Field(default=None, ge=0)
    cache_write_per_million: float | None = Field(default=None, ge=0)


def _pricing_view(model_key: str, entry) -> PricingView:
    return PricingView(
        model_key=model_key,
        input_per_million=entry.input_per_million,
        output_per_million=entry.output_per_million,
        cache_read_per_million=entry.cache_read_per_million,
        cache_write_per_million=entry.cache_write_per_million,
    )


@router.get("/pricing", response_model=list[str])
async def list_pricing(request: Request, actor: str = Depends(require_admin)) -> list[str]:
    return await request.app.state.pricing_store.all_model_keys()


@router.get("/pricing/{model_key}", response_model=PricingView)
async def get_pricing(model_key: str, request: Request, actor: str = Depends(require_admin)) -> PricingView:
    entry = request.app.state.pricing.get(model_key)
    if entry is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"error": {"type": "pricing_not_found"}})
    return _pricing_view(model_key, entry)


@router.patch("/pricing/{model_key}", response_model=PricingView)
async def patch_pricing(
    model_key: str, patch: PricingPatch, request: Request, actor: str = Depends(require_admin)
) -> PricingView:
    before = request.app.state.pricing.get(model_key)
    if before is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"error": {"type": "pricing_not_found"}})

    changes = patch.model_dump(exclude_unset=True)
    for required in ("input_per_million", "output_per_million"):
        if changes.get(required) is None:
            changes.pop(required, None)
    if not changes:
        return _pricing_view(model_key, before)

    try:
        after = await request.app.state.pricing_store.update_pricing(model_key, changes)
    except KeyError as exc:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, detail={"error": {"type": "pricing_not_found"}}
        ) from exc

    await request.app.state.audit_log.record(
        actor=actor,
        action="patch_pricing",
        team_id=model_key,
        before=_pricing_view(model_key, before).model_dump(exclude={"model_key"}),
        after=_pricing_view(model_key, after).model_dump(exclude={"model_key"}),
    )
    return _pricing_view(model_key, after)


# -- Phase 3: health + circuits (read-only, ahead of Phase 4 Grafana) --------


class HealthStatusView(BaseModel):
    provider: str
    model: str
    state: str  # "healthy" | "degraded" | "down" | "unknown"
    sample_count: int
    error_rate: float | None
    p99_latency_ms: float | None
    last_checked_at: float | None


class CircuitStatusView(BaseModel):
    provider: str
    model: str
    state: str  # "closed" | "open" | "half_open"
    opened_at: float | None
    failures_in_window: int
    window_size: int


def _known_provider_models(request: Request) -> list[tuple[str, str]]:
    """Every (provider, model) pair reachable from config/tiers.yaml's
    chains in this environment, deduplicated, skipping any provider whose
    API key isn't configured."""
    tiers_config = request.app.state.tiers_config
    resolved = all_configured_provider_models(tiers_config.all_links())
    return [(provider, model) for _model_id, provider, model in resolved]


@router.get("/health", response_model=list[HealthStatusView])
async def get_health(request: Request, actor: str = Depends(require_admin)) -> list[HealthStatusView]:
    tracker = request.app.state.health_tracker
    statuses = await tracker.list_status(_known_provider_models(request))
    return [
        HealthStatusView(
            provider=s.provider,
            model=s.model,
            state=s.state,
            sample_count=s.sample_count,
            error_rate=s.error_rate,
            p99_latency_ms=s.p99_latency_ms,
            last_checked_at=s.last_checked_at,
        )
        for s in statuses
    ]


@router.get("/circuits", response_model=list[CircuitStatusView])
async def get_circuits(request: Request, actor: str = Depends(require_admin)) -> list[CircuitStatusView]:
    circuit_breaker = request.app.state.circuit_breaker
    statuses = await circuit_breaker.list_status(_known_provider_models(request))
    return [
        CircuitStatusView(
            provider=s.provider,
            model=s.model,
            state=s.state,
            opened_at=s.opened_at,
            failures_in_window=s.failures_in_window,
            window_size=s.window_size,
        )
        for s in statuses
    ]


# -- Phase 9b: semantic response cache admin surface -------------------------
#
# See module docstring. No new route for the team-level toggle itself --
# TeamLimitsPatch above already handles it. What's new: read-only
# visibility and the incident-response purge path.


class CacheScopeView(BaseModel):
    requested_model: str
    scope: str
    exact_entries: int
    semantic_entries: int


class CacheStatsView(BaseModel):
    team_id: str
    cache_enabled_globally: bool
    cache_enabled_for_team: bool
    scopes: list[CacheScopeView]


@router.get("/cache/stats/{team_id}", response_model=CacheStatsView)
async def get_cache_stats(
    team_id: str, request: Request, actor: str = Depends(require_admin)
) -> CacheStatsView:
    team = await request.app.state.team_store.get_team(team_id)
    if team is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"error": {"type": "team_not_found"}})

    settings = get_gateway_settings()
    redis = request.app.state.redis
    from app.caching.fingerprint import scope as _scope

    scopes: list[CacheScopeView] = []
    for model_id in team.allowed_models:
        s = _scope(team=team, requested_model=model_id)
        exact_entries = await redis.hlen(f"cache:exact:{s}")
        semantic_entries = int(await redis.get(f"cache:sem:{s}:count") or 0)
        scopes.append(
            CacheScopeView(
                requested_model=model_id,
                scope=s,
                exact_entries=exact_entries,
                semantic_entries=semantic_entries,
            )
        )

    return CacheStatsView(
        team_id=team_id,
        cache_enabled_globally=settings.cache_enabled,
        cache_enabled_for_team=team.semantic_cache_enabled,
        scopes=scopes,
    )


class CachePurgeResult(BaseModel):
    team_id: str
    purged_scopes: int


@router.post("/cache/purge/{team_id}", response_model=CachePurgeResult)
async def purge_cache(
    team_id: str, request: Request, actor: str = Depends(require_admin)
) -> CachePurgeResult:
    """The incident-response path (docs/PHASE9B_KICKOFF_SCOPING.md Sec 9
    point 6): "ship rollback fast if something breaks" -- an operator who
    just discovered a bad cached answer should not need a deploy to clear
    it. Purges every scope the team could plausibly have written to, one
    per currently-allowed model (scope is keyed on (team, requested_model,
    policy) -- see app/caching/fingerprint.py)."""
    team = await request.app.state.team_store.get_team(team_id)
    if team is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail={"error": {"type": "team_not_found"}})

    cache_gateway = getattr(request.app.state, "cache_gateway", None)
    if cache_gateway is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "error": {
                    "type": "cache_disabled",
                    "message": "Semantic caching is not wired on this gateway instance.",
                }
            },
        )

    await cache_gateway.purge_team(team=team, requested_models=team.allowed_models)

    await request.app.state.audit_log.record(
        actor=actor,
        action="purge_cache",
        team_id=team_id,
        before=None,
        after={"purged_scopes": len(team.allowed_models)},
    )
    return CachePurgeResult(team_id=team_id, purged_scopes=len(team.allowed_models))
