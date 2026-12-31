"""
Phase 12b admin surface for canary routing (docs/phase12/PHASE12_KICKOFF_SCOPING.md G2/G7/G8).

  GET    /admin/routing/canaries                  every canary record
  GET    /admin/routing/canaries/{route}          record + live window per arm + trigger evaluation
  PUT    /admin/routing/canaries/{route}          start a canary, or change the weight of the running one
  POST   /admin/routing/canary-stop/{route}       stop a running canary (weight 0, evidence kept)
  DELETE /admin/routing/canaries/{route}          remove a stopped or rolled-back record (acknowledges a
  rollback)

There is deliberately NO promote endpoint: making a candidate the default is a tier change, a human decision
made through the existing tiers API. The guard can only roll back. Weight is capped by
ROUTING_CANARY_MAX_WEIGHT and a request above it is refused, not silently clamped. Triggers are fixed
when a run
is created. Every write is audited.
"""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from app.api.admin import require_admin
from app.core.pricing import _lookup
from app.providers.registry import UnknownProviderError, resolve_model
from app.routing.canary_store import Canary, CanaryIn
from app.routing.guard import evaluate
from app.routing.window import arm_summary

router = APIRouter(prefix="/admin/routing", tags=["admin"])


def _err(code: int, kind: str, message: str, **extra):
    return HTTPException(code, detail={"error": {"type": kind, "message": message, **extra}})


def _store(request: Request):
    store = request.app.state.canary_store
    if store is None:
        raise _err(503, "canary_disabled", "ROUTING_CANARY_ENABLED is false on this gateway")
    return store


def _settings():
    from app.core.config import get_gateway_settings

    return get_gateway_settings()


def _snap(c: Canary) -> dict:
    return {"state": c.state, "weight": c.weight, "candidate": c.candidate, "run_id": c.run_id}


class ArmView(BaseModel):
    requests: int
    error_rate: float | None
    served_p95_seconds: float | None
    scored: int
    heuristic_bad_rate: float | None
    judge_scored: int
    judge_bad_rate: float | None


class TriggerView(BaseModel):
    name: str
    evaluated: bool
    breached: bool
    observed: float | None
    threshold: float
    n_baseline: int
    n_candidate: int
    note: str | None


class CanaryDetailView(BaseModel):
    canary: Canary
    window_minutes: int
    baseline: ArmView
    candidate: ArmView
    triggers: list[TriggerView]
    duration_hours: float
    min_duration_met: bool
    degraded: bool
    judge_calibrated: bool
    notes: list[str]


@router.get("/canaries", response_model=list[Canary])
async def list_canaries(request: Request, actor: str = Depends(require_admin)):
    return _store(request).all()


@router.get("/canaries/{route:path}", response_model=CanaryDetailView)
async def get_canary(route: str, request: Request, actor: str = Depends(require_admin)):
    store = _store(request)
    canary = await store.read(route)
    if canary is None:
        raise _err(404, "canary_not_found", f"no canary for {route!r}")
    totals = await request.app.state.canary_window.read(route, canary.run_id, canary.triggers.window_minutes)
    calibrated = request.app.state.calibration.status == "calibrated"
    results = evaluate(canary.triggers, totals["baseline"], totals["candidate"], judge_calibrated=calibrated)
    end = canary.rollback.at if canary.rollback else time.time()
    hours = (end - canary.created_at) / 3600.0
    return {
        "canary": canary,
        "window_minutes": canary.triggers.window_minutes,
        "baseline": arm_summary(totals["baseline"]),
        "candidate": arm_summary(totals["candidate"]),
        "triggers": [r.as_dict() for r in results],
        "duration_hours": round(hours, 2),
        "min_duration_met": hours >= canary.triggers.min_duration_hours,
        "degraded": store.degraded,
        "judge_calibrated": calibrated,
        "notes": [
            "Promotion is a tier change made by a person; nothing here promotes automatically.",
            "A trigger that is not 'evaluated' has not seen enough samples; absence of a breach is not "
            "evidence the candidate is as good, only that it has not been shown worse.",
        ],
    }


@router.put("/canaries/{route:path}", response_model=Canary)
async def put_canary(route: str, body: CanaryIn, request: Request, actor: str = Depends(require_admin)):
    store = _store(request)
    s = _settings()
    state = request.app.state

    weight = body.weight if body.weight is not None else s.routing_canary_start_weight
    if weight > s.routing_canary_max_weight:
        raise _err(
            422,
            "weight_above_cap",
            f"weight {weight} exceeds ROUTING_CANARY_MAX_WEIGHT={s.routing_canary_max_weight}",
        )
    chain = state.tiers_config.chain_for(route)
    if chain is None and ":" not in route:
        raise _err(422, "unknown_route", f"{route!r} is neither a configured tier nor a provider:model id")
    head = (chain or [route])[0]
    if body.candidate == head:
        raise _err(422, "candidate_is_baseline_head", "the candidate is already the first link of this route")
    try:
        resolve_model(body.candidate)
    except UnknownProviderError as exc:
        raise _err(422, "candidate_unavailable", str(exc)) from exc
    provider, _, model = body.candidate.partition(":")
    if _lookup(state.pricing, provider, model) is None:
        raise _err(
            422,
            "candidate_unpriced",
            f"no pricing entry for {body.candidate!r}: its spend would be unmetered",
        )

    existing = await store.read(route)
    if existing is not None and existing.state == "active":
        if body.candidate != existing.candidate:
            raise _err(409, "canary_active", "a different canary is running on this route; stop it first")
        if body.triggers is not None and body.triggers != existing.triggers:
            raise _err(
                409,
                "triggers_locked",
                "triggers are fixed for the life of a run; stop it and start a new one",
            )
        updated = await store.set_weight(existing, weight, actor=actor)
        await state.audit_log.record(
            actor=actor,
            action="canary_set_weight",
            team_id=f"canary:{route}",
            before=_snap(existing),
            after=_snap(updated),
        )
        return updated
    if existing is not None and existing.state == "rolled_back" and not body.acknowledge_rollback:
        raise _err(
            409,
            "rollback_not_acknowledged",
            "the previous run was rolled back; set acknowledge_rollback=true to start a new run",
            rollback=existing.rollback.model_dump() if existing.rollback else None,
        )
    created = await store.create(route, body, weight=weight, actor=actor)
    await state.audit_log.record(
        actor=actor,
        action="canary_start",
        team_id=f"canary:{route}",
        before=_snap(existing) if existing else None,
        after=_snap(created),
    )
    return created


@router.post("/canary-stop/{route:path}", response_model=Canary)
async def stop_canary(route: str, request: Request, actor: str = Depends(require_admin)):
    store = _store(request)
    existing = await store.read(route)
    if existing is None or existing.state != "active":
        raise _err(404, "no_active_canary", f"no running canary for {route!r}")
    stopped = await store.stop(existing, actor=actor)
    await request.app.state.audit_log.record(
        actor=actor,
        action="canary_stop",
        team_id=f"canary:{route}",
        before=_snap(existing),
        after=_snap(stopped),
    )
    return stopped


@router.delete("/canaries/{route:path}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_canary(route: str, request: Request, actor: str = Depends(require_admin)):
    store = _store(request)
    existing = await store.read(route)
    if existing is None:
        raise _err(404, "canary_not_found", f"no canary for {route!r}")
    if existing.state == "active":
        raise _err(409, "canary_active", "stop the canary before deleting its record")
    await store.delete(route)
    await request.app.state.audit_log.record(
        actor=actor, action="canary_delete", team_id=f"canary:{route}", before=_snap(existing), after=None
    )
