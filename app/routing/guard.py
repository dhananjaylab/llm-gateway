"""
Canary rollback guard (Phase 12b, docs/phase12/PHASE12_KICKOFF_SCOPING.md G8/G10).

`evaluate()` is pure: candidate vs baseline window totals + the run's pre-registered triggers -> one
result per
trigger. `CanaryGuard` runs it on an interval for every active canary and, on a breach, rolls the canary
back to
weight 0. It can do nothing else: it has no code path that raises a weight or promotes a candidate.

A trigger fires only when BOTH arms have enough samples (a quiet route is never rolled back on noise), and the
two quality triggers use a Newcombe interval on the difference of two proportions, so a breach means "the
candidate is worse by at least the threshold with ~95% confidence", not "the point estimate crossed it".
The judge trigger is evaluated only while the judge is calibrated (G10).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
from dataclasses import asdict, dataclass

from app.quality.stats import wilson
from app.routing.canary_store import Canary, CanaryTriggers
from app.routing.window import CanaryWindow, Totals, arm_summary

logger = logging.getLogger("gateway.routing.guard")

GUARD_ACTOR = "system:canary-guard"


@dataclass
class TriggerResult:
    name: str
    evaluated: bool  # False: not enough samples, or not applicable
    breached: bool
    observed: float | None
    threshold: float
    n_baseline: int
    n_candidate: int
    note: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)


def newcombe_diff_lower(k1: int, n1: int, k2: int, n2: int) -> float:
    """Lower bound of the 95% Newcombe interval for p1 - p2 (arm 1 = candidate, arm 2 = baseline)."""
    p1, p2 = k1 / n1, k2 / n2
    l1, _u1 = wilson(k1, n1)
    _l2, u2 = wilson(k2, n2)
    return (p1 - p2) - math.sqrt((p1 - l1) ** 2 + (u2 - p2) ** 2)


def _error(t: CanaryTriggers, base: Totals, cand: Totals) -> TriggerResult:
    r = TriggerResult("error_rate", False, False, None, t.error_ratio_max, base.n, cand.n)
    if base.n < t.min_samples_error or cand.n < t.min_samples_error:
        r.note = f"needs {t.min_samples_error} requests per arm"
        return r
    b, c = base.err / base.n, cand.err / cand.n
    r.evaluated = True
    r.observed = c / max(b, 0.01)
    # a rate ratio alone is noise-prone at low counts: also require the candidate's Wilson LOWER bound to
    # clear the baseline's observed rate
    r.breached = c >= t.error_ratio_max * max(b, 0.01) and wilson(cand.err, cand.n)[0] > b
    return r


def _latency(t: CanaryTriggers, base: Totals, cand: Totals) -> TriggerResult:
    r = TriggerResult("latency_p95", False, False, None, t.latency_ratio_max, base.n_latency, cand.n_latency)
    if base.n_latency < t.min_samples_latency or cand.n_latency < t.min_samples_latency:
        r.note = f"needs {t.min_samples_latency} served requests per arm"
        return r
    pb, pc = base.p95, cand.p95
    if not pb or not pc:
        return r
    r.evaluated = True
    r.observed = pc / pb
    r.breached = r.observed >= t.latency_ratio_max
    return r


def _quality(name, k_c, n_c, k_b, n_b, gap_min, min_samples) -> TriggerResult:
    r = TriggerResult(name, False, False, None, gap_min, n_b, n_c)
    if n_b < min_samples or n_c < min_samples:
        r.note = f"needs {min_samples} scored samples per arm"
        return r
    r.evaluated = True
    r.observed = newcombe_diff_lower(k_c, n_c, k_b, n_b)
    r.breached = r.observed >= gap_min
    return r


def evaluate(t: CanaryTriggers, base: Totals, cand: Totals, *, judge_calibrated: bool) -> list[TriggerResult]:
    out = [
        _error(t, base, cand),
        _latency(t, base, cand),
        _quality(
            "heuristic_bad_rate_gap",
            cand.bad,
            cand.scored,
            base.bad,
            base.scored,
            t.quality_gap_min,
            t.min_samples_quality,
        ),
    ]
    if judge_calibrated:
        out.append(
            _quality(
                "judge_bad_rate_gap",
                cand.jbad,
                cand.jscored,
                base.jbad,
                base.jscored,
                t.judge_gap_min,
                t.min_samples_quality,
            )
        )
    else:
        out.append(
            TriggerResult(
                "judge_bad_rate_gap",
                False,
                False,
                None,
                t.judge_gap_min,
                base.jscored,
                cand.jscored,
                note="judge not calibrated: heuristics only (G10)",
            )
        )
    return out


class CanaryGuard:
    def __init__(
        self,
        *,
        store,
        window: CanaryWindow,
        settings,
        metrics=None,
        audit=None,
        calibration_status=lambda: "none",
    ) -> None:
        self._store = store
        self._window = window
        self._s = settings
        self._metrics = metrics
        self._audit = audit
        self._calibration_status = calibration_status
        self._task: asyncio.Task | None = None

    async def check_once(self) -> list[Canary]:
        """One pass over every active canary. Returns the canaries rolled back by THIS call."""
        rolled: list[Canary] = []
        try:
            await self._window.flush()  # include this pod's own recent traffic
            for canary in self._store.active():
                totals = await self._window.read(canary.tier, canary.run_id, canary.triggers.window_minutes)
                calibrated = self._calibration_status() == "calibrated"
                results = evaluate(
                    canary.triggers, totals["baseline"], totals["candidate"], judge_calibrated=calibrated
                )
                breached = [r for r in results if r.breached]
                if not breached:
                    continue
                first = breached[0]
                done = await self._store.rollback(
                    canary.tier,
                    canary.run_id,
                    trigger=first.name,
                    # Phase 13a: everything the decision was made from. The window counters it is computed
                    # from expire, so this is the only place the numbers survive.
                    detail={
                        "breached": [r.as_dict() for r in breached],
                        "candidate": canary.candidate,
                        "results": [r.as_dict() for r in results],
                        "arms": {arm: arm_summary(totals[arm]) for arm in ("baseline", "candidate")},
                        "window_minutes": canary.triggers.window_minutes,
                        "judge_calibrated": calibrated,
                    },
                )
                if done is None:
                    continue  # another pod (or an admin) got there first
                rolled.append(done)
                if self._metrics is not None:
                    self._metrics.canary_rollbacks_total.labels(tier=canary.tier, trigger=first.name).inc()
                logger.warning(
                    "canary rolled back: tier=%s candidate=%s trigger=%s",
                    canary.tier,
                    canary.candidate,
                    first.name,
                )
                await self._record_audit(canary, done)
            self._store.set_guard_blind(False)
        except Exception:
            # Cannot see the counters => cannot guard => the candidate gets no traffic until we can.
            logger.warning("canary guard pass failed; pinning canaries to 0%", exc_info=True)
            if self._metrics is not None:
                self._metrics.canary_guard_errors_total.inc()
            self._store.set_guard_blind(True)
        return rolled

    async def _record_audit(self, before: Canary, after: Canary) -> None:
        if self._audit is None:
            return
        try:
            await self._audit.record(
                actor=GUARD_ACTOR,
                action="canary_rollback",
                team_id=f"canary:{before.tier}",
                before={"state": before.state, "weight": before.weight, "candidate": before.candidate},
                # `detail` also goes to the audit log because the canary record itself is removed when
                # someone acknowledges the rollback (DELETE, or a new run on the route).
                after={
                    "state": after.state,
                    "weight": 0.0,
                    "trigger": after.rollback.trigger,
                    "detail": after.rollback.detail,
                },
            )
        except Exception:
            logger.warning("canary rollback audit failed", exc_info=True)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="canary-guard")

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self._s.routing_guard_interval_seconds)
            await self.check_once()

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
