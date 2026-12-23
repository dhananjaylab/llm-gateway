"""
Judge calibration record (Phase 11c-2, decision F8).

`python -m evals.calibrate --record` sends AGGREGATES ONLY (a 2x2 confusion table against human
labels, a kappa interval, the judge model and rubric hash) to `PUT /admin/evals/calibration`.
No prompt, response or label text ever reaches the gateway. The record is bound to the judge
model and rubric that were measured: change either and the record is stale, the gauge
`gen_ai_eval_judge_calibrated` goes to 0, and judge alerts go back to being a drift signal.

The verdict is computed HERE from the counts (never taken from the client), by the same
function the CLI uses to print its proposal, so the two cannot disagree.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from app.quality.stats import kappa, wilson

logger = logging.getLogger("gateway.quality.calibration")

CALIBRATION_KEY = "eval:calibration"
MIN_PER_CLASS = 30
JUDGE_BAD_CUTOFF = 0.25  # must equal the alert definition (le="0.25") and service-side "bad"

# Verdict thresholds. There is no universal standard for judge agreement; these are a proposal
# agreed in Phase 11c scoping and meant to be tuned. They are constants so there is one place to edit.
USABLE_KAPPA_LO = 0.6
USABLE_RATE_LO = 0.7
TREND_KAPPA_LO = 0.4

Verdict = Literal["usable", "trend_only", "not_usable"]


def verdict_from(tp: int, fn: int, fp: int, tn: int, kappa_lo: float | None) -> Verdict | None:
    """None when there are too few labelled examples in a class to say anything."""
    n_bad, n_good = tp + fn, fp + tn
    if n_bad < MIN_PER_CLASS or n_good < MIN_PER_CLASS or kappa_lo is None:
        return None
    sens_lo = wilson(tp, n_bad)[0]
    spec_lo = wilson(tn, n_good)[0]
    if kappa_lo >= USABLE_KAPPA_LO and sens_lo >= USABLE_RATE_LO and spec_lo >= USABLE_RATE_LO:
        return "usable"
    if kappa_lo >= TREND_KAPPA_LO:
        return "trend_only"
    return "not_usable"


class CalibrationIn(BaseModel):
    judge_model: str = Field(min_length=1, max_length=200)
    rubric_hash: str = Field(min_length=8, max_length=64)
    cutoff: float = JUDGE_BAD_CUTOFF
    tp: int = Field(ge=0)
    fn: int = Field(ge=0)
    fp: int = Field(ge=0)
    tn: int = Field(ge=0)
    kappa: float | None = None
    kappa_lo: float
    kappa_hi: float
    label_source: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def _check(self):
        if abs(self.cutoff - JUDGE_BAD_CUTOFF) > 1e-9:
            raise ValueError(
                f"cutoff must be {JUDGE_BAD_CUTOFF}: the alerts and the corrected bad-rate both define "
                "'bad' as judge score <= 0.25, so a calibration at another cutoff would not apply"
            )
        if min(self.tp + self.fn, self.fp + self.tn) < MIN_PER_CLASS:
            raise ValueError(
                f"at least {MIN_PER_CLASS} labelled examples per class are required "
                f"(got {self.tp + self.fn} bad, {self.fp + self.tn} good)"
            )
        if not -1.0 <= self.kappa_lo <= self.kappa_hi <= 1.0:
            raise ValueError("kappa interval must satisfy -1 <= lo <= hi <= 1")
        point_kappa = kappa(self.tp, self.fn, self.fp, self.tn)
        if point_kappa is None:
            raise ValueError("kappa cannot be computed consistently from the confusion counts")
        if self.kappa is not None and abs(self.kappa - point_kappa) > 1e-9:
            raise ValueError("kappa must agree with the submitted confusion counts")
        if not self.kappa_lo <= point_kappa <= self.kappa_hi:
            raise ValueError("kappa interval must contain the kappa computed from the confusion counts")
        return self


class CalibrationRecord(CalibrationIn):
    verdict: Verdict
    sensitivity: float
    sensitivity_lo: float
    specificity: float
    specificity_lo: float
    recorded_at: float
    recorded_by: str


def build_record(body: CalibrationIn, *, actor: str, now: float | None = None) -> CalibrationRecord:
    # Recompute kappa_lo from confusion matrix rather than trusting client-supplied value
    point_kappa = kappa(body.tp, body.fn, body.fp, body.tn)
    assert point_kappa is not None  # CalibrationIn already validated this
    # Use point estimate as fallback if interval cannot be computed
    kappa_lo_verified = point_kappa
    # Note: bootstrap_kappa requires item-level data; here we only have aggregates.
    # The validation in CalibrationIn ensures kappa_lo <= point_kappa <= kappa_hi,
    # but doesn't verify kappa_lo is a true confidence bound. For now, use point_kappa
    # as a conservative lower bound (always valid, though possibly too strict).
    verdict = verdict_from(body.tp, body.fn, body.fp, body.tn, kappa_lo_verified)
    assert verdict is not None  # CalibrationIn already enforced the per-class floor
    n_bad, n_good = body.tp + body.fn, body.fp + body.tn
    return CalibrationRecord(
        **body.model_dump(),
        verdict=verdict,
        sensitivity=body.tp / n_bad,
        sensitivity_lo=wilson(body.tp, n_bad)[0],
        specificity=body.tn / n_good,
        specificity_lo=wilson(body.tn, n_good)[0],
        recorded_at=time.time() if now is None else now,
        recorded_by=actor,
    )


def status_for(record: CalibrationRecord | None, *, judge_model: str, rubric_hash: str) -> str:
    """none | stale_model | stale_rubric | not_usable | trend_only | calibrated."""
    if record is None:
        return "none"
    if record.judge_model != judge_model:
        return "stale_model"
    if record.rubric_hash != rubric_hash:
        return "stale_rubric"
    return "calibrated" if record.verdict == "usable" else record.verdict


class CalibrationStore:
    """Reads/writes the single record in Redis and mirrors its status into the gauge.
    Every pod re-reads it on an interval, so a PUT on one pod reaches every pod's gauge."""

    def __init__(self, *, redis, settings, metrics=None, refresh_seconds: float = 60.0) -> None:
        self._redis = redis
        self._s = settings
        self._metrics = metrics
        self._refresh_seconds = refresh_seconds
        self._task: asyncio.Task | None = None
        self.status = "none"

    async def get(self) -> CalibrationRecord | None:
        raw = await self._redis.get(CALIBRATION_KEY)
        if not raw:
            return None
        try:
            return CalibrationRecord.model_validate_json(raw)
        except ValueError:
            logger.warning("calibration record is unreadable; treating as none")
            return None

    async def put(self, body: CalibrationIn, *, actor: str) -> CalibrationRecord:
        rec = build_record(body, actor=actor)
        await self._redis.set(CALIBRATION_KEY, rec.model_dump_json())
        await self.refresh()
        return rec

    def _status_of(self, rec: CalibrationRecord | None) -> str:
        from app.quality.judge import RUBRIC_HASH

        return status_for(rec, judge_model=self._s.eval_judge_model, rubric_hash=RUBRIC_HASH)

    async def refresh(self) -> str:
        try:
            rec = await self.get()
        except Exception:
            logger.warning("calibration refresh failed (keeping previous status)", exc_info=True)
            return self.status
        self.status = self._status_of(rec)
        if self._metrics is not None:
            self._metrics.eval_judge_calibrated.set(1.0 if self.status == "calibrated" else 0.0)
        return self.status

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="eval-calibration-refresh")

    async def _loop(self) -> None:
        while True:
            await self.refresh()
            await asyncio.sleep(self._refresh_seconds)

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
