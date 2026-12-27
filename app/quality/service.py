"""
Online sampled quality scoring (Phase 11b, docs/PHASE11_KICKOFF_SCOPING.md E2-E8).

Request path:  QualityService.observe() -- synchronous, no I/O, never raises,
never awaits. It decides whether to sample, takes a redacted + length-capped
copy of the pair, and puts it on a bounded asyncio.Queue. A full queue drops
the sample (counted) rather than blocking: evals observe, they never delay,
alter or reject a request (E8).

Worker path:   N background tasks pull jobs, run the scorers, and write scores
to three sinks: the `gen_ai_eval_score` histogram, a `gen_ai.evaluation.result`
OTel event (Development status -- the name may change) and a capped Redis
stream `eval:results`. Only scores and ids are stored; the sampled content
exists only inside the queue/worker and is discarded when scoring ends, and on
shutdown whatever is still queued is discarded unscored.

Privacy invariants (each has a test):
  * team must opt in (`TeamConfig.eval_enabled`) AND the gateway switch is on;
  * content is passed through redact_pii() regardless of the team's own policy;
  * content never reaches logs, span attributes, metric labels or Redis;
  * the judge team's own traffic is never sampled (loop guard).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import time
from collections import deque
from dataclasses import dataclass

from opentelemetry import trace
from opentelemetry.trace import Link, SpanKind

from app.core.policy import redact_pii
from app.quality.judge import JudgeError
from app.quality.scorers import Sample, Scorer
from app.quality.streaming import StreamCapture

logger = logging.getLogger("gateway.quality")

STREAM_KEY = "eval:results"
REASON_BASE = "base"
REASON_FALLBACK = "fallback"
REASON_SEMANTIC_HIT = "semantic_cache_hit"
REASON_STREAM = "stream"  # recorded in the eval stream; not a boost reason, not a metric label
_BOOST_REASONS = {REASON_FALLBACK, REASON_SEMANTIC_HIT}


def sampled_for(reasons: tuple[str, ...]) -> str:
    """The single `sampled_for` label value for a sample. Semantic-cache hits win over
    fallback because that is the population the cache audit compares with `base`."""
    if REASON_SEMANTIC_HIT in reasons:
        return REASON_SEMANTIC_HIT
    if REASON_FALLBACK in reasons:
        return REASON_FALLBACK
    return REASON_BASE


class Sampler:
    """Rate decision + per-minute cap. Clock and RNG are injectable for tests."""

    def __init__(
        self,
        *,
        base_rate: float,
        boost_rate: float,
        max_per_minute: int,
        rng=random.random,
        clock=time.monotonic,
    ) -> None:
        self._base, self._boost, self._cap = base_rate, boost_rate, max_per_minute
        self._rng, self._clock = rng, clock
        self._stamps: deque[float] = deque()

    def rate_for(self, team_rate: float | None, reasons: tuple[str, ...]) -> float:
        rate = self._base if team_rate is None else team_rate
        if any(r in _BOOST_REASONS for r in reasons):
            rate = max(rate, self._boost)
        return rate

    def draw(self, rate: float) -> bool:
        return rate > 0 and self._rng() < rate

    def take_slot(self) -> bool:
        now = self._clock()
        while self._stamps and now - self._stamps[0] >= 60.0:
            self._stamps.popleft()
        if len(self._stamps) >= self._cap:
            return False
        self._stamps.append(now)
        return True


@dataclass(frozen=True, slots=True)
class _Job:
    sample: Sample
    span_context: object | None  # the request's span context, for an OTel link
    canary: tuple[str, str, str] | None = None  # (tier, run_id, variant) -- Phase 12b attribution


def _cap(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit]


class QualityService:
    def __init__(
        self,
        *,
        settings,
        redis,
        metrics=None,
        tracer=None,
        scorers: list[Scorer] | None = None,
        judge=None,
        sampler: Sampler | None = None,
        canary_window=None,
    ) -> None:
        self._s = settings
        self._redis = redis
        self._metrics = metrics
        self._tracer = tracer
        self._canary_window = canary_window  # Phase 12b: where canary-arm scores are counted
        self._scorers: list[Scorer] = list(scorers or [])
        self._judge = judge
        self._sampler = sampler or Sampler(
            base_rate=settings.eval_base_sample_rate,
            boost_rate=settings.eval_boost_sample_rate,
            max_per_minute=settings.eval_max_per_minute,
        )
        self._queue: asyncio.Queue[_Job] = asyncio.Queue(maxsize=settings.eval_queue_max)
        self._workers: list[asyncio.Task] = []
        self._inflight = 0  # jobs a worker has taken but not finished (for drain-in-tests)

    # -- request path ---------------------------------------------------------

    def observe(
        self,
        *,
        team,
        request,
        response,
        reasons: tuple[str, ...] = (),
        canary: tuple[str, str, str] | None = None,
    ) -> bool:
        """Maybe enqueue a redacted copy. Returns True iff queued. Never raises."""
        try:
            return self._observe(
                team=team, request=request, response=response, reasons=reasons, canary=canary
            )
        except Exception:
            logger.warning("quality observe failed (ignored)", exc_info=True)
            self._drop("observe_error")
            return False

    def _observe(self, *, team, request, response, reasons, canary=None) -> bool:
        if not team.eval_enabled or team.team_id == self._s.eval_judge_team_id:
            return False
        choice = response.choices[0] if response.choices else None
        if choice is None or not choice.message.content:
            return False  # tool-call-only / empty: nothing to score
        reasons = reasons or (REASON_BASE,)
        if not self._sampler.draw(self._sampler.rate_for(team.eval_sample_rate, reasons)):
            return False
        if not self._sampler.take_slot():
            self._drop("rate_cap")
            return False
        return self._enqueue(
            team=team,
            request=request,
            response_id=response.id,
            provider=response.provider,
            model=response.model_served,
            text=choice.message.content,
            finish_reason=choice.finish_reason,
            reasons=tuple(reasons),
            canary=canary,
        )

    def _enqueue(
        self, *, team, request, response_id, provider, model, text, finish_reason, reasons, canary
    ) -> bool:
        limit = self._s.eval_max_content_chars
        messages = tuple((m.role, _cap(redact_pii(m.content), limit)) for m in request.messages if m.content)
        rf = getattr(request, "response_format", None)
        sample = Sample(
            response_id=response_id,
            team_id=team.team_id,
            route=request.model,
            provider=provider,
            model=model,
            system=None,  # the policy prefix is deliberately not forwarded to the judge
            messages=messages,
            response_text=_cap(redact_pii(text), limit),
            finish_reason=finish_reason,
            json_expected=rf is not None and rf.type != "text",
            max_tokens=request.max_tokens,
            reasons=tuple(reasons),
        )
        ctx = trace.get_current_span().get_span_context()
        job = _Job(sample, ctx if ctx.is_valid else None, canary)
        try:
            self._queue.put_nowait(job)
        except asyncio.QueueFull:
            self._drop("queue_full")
            return False
        self._set_depth()
        return True

    # -- streaming (Phase 12c) ------------------------------------------------

    def begin_stream(self, *, team, request) -> StreamCapture | None:
        """Decide BEFORE the first chunk whether this stream is sampled; returns the capture to feed, or None.
        Same opt-in, judge-team exclusion, base/team rate and per-minute cap as a non-streaming response;
        no fallback boost, because which model will serve is not known yet. Never raises."""
        try:
            if not team.eval_enabled or team.team_id == self._s.eval_judge_team_id:
                return None
            if not self._sampler.draw(self._sampler.rate_for(team.eval_sample_rate, (REASON_BASE,))):
                return None
            if not self._sampler.take_slot():
                self._drop("rate_cap")
                return None
            return StreamCapture(
                limit=self._s.eval_stream_capture_chars, reasons=(REASON_BASE, REASON_STREAM)
            )
        except Exception:
            logger.warning("quality begin_stream failed (ignored)", exc_info=True)
            self._drop("observe_error")
            return None

    def finish_stream(self, *, team, request, capture: StreamCapture) -> bool:
        """Called once, after the stream ended. Queues a clean capture for scoring; counts the skip otherwise.
        Never raises."""
        try:
            skip = capture.skip_reason()
            if skip is not None:
                if self._metrics is not None:
                    self._metrics.eval_stream_skipped_total.labels(reason=skip).inc()
                return False
            return self._enqueue(
                team=team,
                request=request,
                response_id=capture.response_id,
                provider=capture.provider,
                model=capture.model_served,
                text=capture.text,
                finish_reason=capture.finish_reason,
                reasons=capture.reasons,
                canary=None,
            )
        except Exception:
            logger.warning("quality finish_stream failed (ignored)", exc_info=True)
            self._drop("observe_error")
            return False

    # -- worker path ----------------------------------------------------------

    def start(self) -> None:
        if self._workers:
            return
        for _ in range(max(1, self._s.eval_worker_concurrency)):
            self._workers.append(asyncio.create_task(self._worker()))

    async def aclose(self) -> None:
        """Stop workers and discard anything still queued (content is never persisted)."""
        for t in self._workers:
            t.cancel()
        for t in self._workers:
            with contextlib.suppress(asyncio.CancelledError):
                await t
        self._workers.clear()
        while not self._queue.empty():
            self._queue.get_nowait()
        self._set_depth()

    async def join(self) -> None:
        """Wait until the queue is empty and no job is in flight (tests and drain)."""
        while not self._queue.empty() or self._inflight:
            await asyncio.sleep(0)

    async def _worker(self) -> None:
        while True:
            job = await self._queue.get()
            self._inflight += 1
            self._set_depth()
            try:
                await self._process(job)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("quality worker error (sample discarded)", exc_info=True)
                self._drop("worker_error")
            finally:
                self._inflight -= 1

    async def _process(self, job: _Job) -> None:
        sample = job.sample
        scores: dict[str, float] = {}
        for scorer in self._scorers:
            try:
                value = await scorer.score(sample)
            except Exception:
                self._drop("scorer_error")
                continue
            if value is not None:
                scores[scorer.name] = value
        if self._judge is not None:
            try:
                value = await self._judge.score(sample)
                if value is not None:
                    scores[self._judge.name] = value
            except JudgeError as exc:
                self._drop(f"judge_{exc.reason}")
            except Exception:
                self._drop("judge_error")
        if not scores:
            return
        for name, value in scores.items():
            self._emit_metric(sample, name, value)
        if self._metrics is not None:
            self._metrics.eval_scored_total.labels(team_id=sample.team_id).inc()
        self._count_canary(job, scores)
        self._emit_event(job, scores)
        await self._write_stream(sample, scores)

    def _count_canary(self, job: _Job, scores: dict[str, float]) -> None:
        if job.canary is None or self._canary_window is None:
            return
        from app.routing.compare import (
            BINARY_SCORERS,
            is_bad,
        )  # local: keeps quality importable without routing

        tier, run_id, variant = job.canary
        binary = [v for k, v in scores.items() if k in BINARY_SCORERS]
        bad = any(is_bad(k, v) for k, v in scores.items() if k in BINARY_SCORERS) if binary else None
        judge_bad = is_bad("judge", scores["judge"]) if "judge" in scores else None
        self._canary_window.record_quality(tier, run_id, variant, bad=bad, judge_bad=judge_bad)
        if self._metrics is not None and bad is not None:
            self._metrics.canary_scored_total.labels(
                tier=tier, variant=variant, result="bad" if bad else "ok"
            ).inc()

    # -- sinks ----------------------------------------------------------------

    def _emit_metric(self, sample: Sample, scorer: str, value: float) -> None:
        if self._metrics is not None:
            self._metrics.eval_score.labels(
                route=sample.route,
                model=sample.model,
                provider=sample.provider,
                scorer=scorer,
                sampled_for=sampled_for(sample.reasons),
            ).observe(value)

    def _emit_event(self, job: _Job, scores: dict[str, float]) -> None:
        if self._tracer is None:
            return
        sample = job.sample
        links = [Link(job.span_context)] if job.span_context is not None else []
        with self._tracer.start_as_current_span(
            "gen_ai.evaluation", kind=SpanKind.INTERNAL, links=links
        ) as span:
            for name, value in scores.items():
                span.add_event(
                    "gen_ai.evaluation.result",
                    {
                        "gen_ai.evaluation.name": name,
                        "gen_ai.evaluation.score.value": value,
                        "gen_ai.response.id": sample.response_id,
                        "gen_ai.client.team_id": sample.team_id,
                    },
                )

    async def _write_stream(self, sample: Sample, scores: dict[str, float]) -> None:
        fields = {
            "ts": f"{time.time():.3f}",
            "team_id": sample.team_id,
            "response_id": sample.response_id,
            "route": sample.route,
            "provider": sample.provider,
            "model": sample.model,
            "reasons": ",".join(sample.reasons),
            "scores": json.dumps(scores, sort_keys=True),
        }
        if self._judge is not None:
            fields["judge_model"] = self._judge.model
            family = self._judge.provider_family
            fields["judge_same_provider"] = "1" if family and family == sample.provider else "0"
        try:
            await self._redis.xadd(STREAM_KEY, fields, maxlen=self._s.eval_stream_maxlen, approximate=True)
        except Exception:
            logger.warning("eval stream write failed (score kept in metrics)", exc_info=True)
            self._drop("sink_error")

    # -- accounting -----------------------------------------------------------

    def _drop(self, reason: str) -> None:
        if self._metrics is not None:
            self._metrics.eval_dropped_total.labels(reason=reason).inc()

    def _set_depth(self) -> None:
        if self._metrics is not None:
            self._metrics.eval_queue_depth.set(self._queue.qsize())
