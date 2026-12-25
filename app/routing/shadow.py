"""
Shadow mirror (Phase 12a, docs/phase12/PHASE12_KICKOFF_SCOPING.md G4/G5/G10).

After the client has its answer, a SAMPLED copy of the request is replayed to a candidate model and both
answers are scored with the same scorers, so a model or provider change can be judged on real traffic
without any user ever seeing the candidate.

Request path:  ShadowMirror.observe() -- synchronous, no I/O, never raises, never awaits. It decides whether
to mirror and puts a job on a bounded queue; a full queue drops the sample (counted). Nothing here can delay,
alter or fail the client's response.

Worker path:   the candidate is called THROUGH this gateway (in-process ASGI client) as the dedicated
`system-shadow` team, so the call is authenticated, rate-limited, budgeted, routed and traced like any other
request. That team has caching off (so a mirrored call can neither read nor poison the shared cache) and an
explicit allow-list (so a candidate nobody approved cannot receive prompts). Both arms are scored; metrics and
one record per pair (scores, latencies, costs, ids -- no content) are written.

Privacy / safety invariants (each has a test):
  * a team must opt in (`TeamConfig.shadow_enabled`) AND the gateway switch is on AND the route has a rule;
  * the shadow and judge teams are never mirrored (loop guard);
  * tool-calling and empty responses are never mirrored; the candidate call is always non-streaming;
  * the replayed request and both answers live only in the queue/worker and are discarded after scoring;
    on shutdown whatever is still queued is discarded unscored;
  * content never reaches logs, span attributes, metric labels or Redis;
  * the judge scores a pair only when the judge is calibrated (G10).

What this does not tell you: whether either answer is correct, anything about streaming traffic, or how the
candidate behaves under tool use.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import time
from dataclasses import dataclass

import httpx

from app.core.policy import redact_pii
from app.core.pricing import calculate_cost_usd
from app.core.schema import Usage
from app.quality.judge import JudgeError
from app.quality.scorers import Sample, Scorer
from app.quality.service import Sampler

logger = logging.getLogger("gateway.routing.shadow")

PAIRS_STREAM_KEY = "shadow:pairs"
REASON_SHADOW = "shadow"


def _cap(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit]


@dataclass(frozen=True, slots=True)
class _Job:
    body: dict  # the replay request (content!) -- memory only
    route: str
    candidate: str
    team_id: str
    response_id: str
    primary_sample: Sample
    primary_latency_ms: float
    primary_cost_usd: float | None


class _DropPair(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ShadowMirror:
    def __init__(
        self,
        *,
        settings,
        redis,
        rules,
        client: httpx.AsyncClient,
        metrics=None,
        scorers: list[Scorer] | None = None,
        judge=None,
        calibration_status=lambda: "none",
        pricing=lambda: None,
        sampler: Sampler | None = None,
    ) -> None:
        self._s = settings
        self._redis = redis
        self._rules = rules
        self._client = client
        self._metrics = metrics
        self._scorers: list[Scorer] = list(scorers or [])
        self._judge = judge
        self._calibration_status = calibration_status
        self._pricing = pricing
        # reuse the 11b rate+cap helper; boost is irrelevant here (no boost reasons are ever passed)
        self._sampler = sampler or Sampler(
            base_rate=settings.shadow_default_rate,
            boost_rate=settings.shadow_default_rate,
            max_per_minute=settings.shadow_max_per_minute,
            rng=random.random,
        )
        self._queue: asyncio.Queue[_Job] = asyncio.Queue(maxsize=settings.shadow_queue_max)
        self._workers: list[asyncio.Task] = []
        self._inflight = 0

    # -- request path ----------------------------------------------------------------

    def observe(self, *, team, request, response, latency_s: float, cost_usd: float | None) -> bool:
        """Maybe enqueue a replay. Returns True iff queued. Never raises."""
        try:
            return self._observe(
                team=team, request=request, response=response, latency_s=latency_s, cost_usd=cost_usd
            )
        except Exception:
            logger.warning("shadow observe failed (ignored)", exc_info=True)
            self._drop("observe_error")
            return False

    def _observe(self, *, team, request, response, latency_s, cost_usd) -> bool:
        s = self._s
        if not team.shadow_enabled or team.team_id in (s.shadow_team_id, s.eval_judge_team_id):
            return False
        rule = self._rules.get(request.model)
        if rule is None:
            return False
        choice = response.choices[0] if response.choices else None
        if choice is None or not choice.message.content or request.tools or request.stream:
            return False
        if rule.candidate == f"{response.provider}:{response.model_served}":
            return False  # the candidate already answered; nothing to compare
        rate = min(rule.rate if rule.rate is not None else s.shadow_default_rate, s.shadow_max_rate)
        if not self._sampler.draw(rate):
            return False
        if not self._sampler.take_slot():
            self._drop("rate_cap")
            return False

        limit = s.eval_max_content_chars
        messages = tuple((m.role, _cap(redact_pii(m.content), limit)) for m in request.messages if m.content)
        rf = getattr(request, "response_format", None)
        primary = Sample(
            response_id=response.id,
            team_id=team.team_id,
            route=request.model,
            provider=response.provider,
            model=response.model_served,
            system=None,
            messages=messages,
            response_text=_cap(redact_pii(choice.message.content), limit),
            finish_reason=choice.finish_reason,
            json_expected=rf is not None and rf.type != "text",
            max_tokens=request.max_tokens,
            reasons=(REASON_SHADOW,),
        )
        body = request.model_dump(mode="json", exclude_none=True)
        body["model"] = rule.candidate
        body["stream"] = False
        job = _Job(
            body=body,
            route=request.model,
            candidate=rule.candidate,
            team_id=team.team_id,
            response_id=response.id,
            primary_sample=primary,
            primary_latency_ms=latency_s * 1000.0,
            primary_cost_usd=cost_usd,
        )
        try:
            self._queue.put_nowait(job)
        except asyncio.QueueFull:
            self._drop("queue_full")
            return False
        self._set_depth()
        return True

    # -- worker path -----------------------------------------------------------------

    def start(self) -> None:
        if self._workers:
            return
        for _ in range(max(1, self._s.shadow_worker_concurrency)):
            self._workers.append(asyncio.create_task(self._worker()))

    async def aclose(self) -> None:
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
            except _DropPair as exc:
                self._drop(exc.reason)
            except Exception:
                logger.warning("shadow worker error (pair discarded)", exc_info=True)
                self._drop("worker_error")
            finally:
                self._inflight -= 1

    async def _call_candidate(self, job: _Job) -> tuple[dict, float]:
        started = time.perf_counter()
        try:
            resp = await self._client.post(
                "/v1/chat/completions",
                json=job.body,
                headers={"X-Gateway-API-Key": self._s.shadow_api_key or ""},
                timeout=self._s.shadow_timeout_seconds,
            )
        except httpx.TimeoutException as exc:
            raise _DropPair("candidate_timeout") from exc
        except httpx.HTTPError as exc:
            raise _DropPair("candidate_error") from exc
        latency_ms = (time.perf_counter() - started) * 1000.0
        if resp.status_code == 402:
            raise _DropPair("candidate_budget")
        if resp.status_code == 429:
            raise _DropPair("candidate_rate_limited")
        if resp.status_code != 200:
            raise _DropPair("candidate_error")
        try:
            return resp.json(), latency_ms
        except ValueError as exc:
            raise _DropPair("candidate_error") from exc

    async def _score(self, sample: Sample, *, use_judge: bool) -> dict[str, float]:
        scores: dict[str, float] = {}
        for scorer in self._scorers:
            try:
                value = await scorer.score(sample)
            except Exception as exc:
                raise _DropPair("scorer_error") from exc
            if value is not None:
                scores[scorer.name] = value
        if use_judge:
            try:
                value = await self._judge.score(sample)
            except JudgeError as exc:
                raise _DropPair(f"judge_{exc.reason}") from exc
            except Exception as exc:
                raise _DropPair("judge_error") from exc
            if value is not None:
                scores[self._judge.name] = value
        return scores

    def _candidate_cost(self, data: dict, provider: str, model: str) -> float | None:
        try:
            usage = Usage(**{k: v for k, v in (data.get("usage") or {}).items() if k in Usage.model_fields})
            table = self._pricing()
            return None if table is None else calculate_cost_usd(table, provider, model, usage)
        except Exception:
            return None

    async def _process(self, job: _Job) -> None:
        data, cand_latency_ms = await self._call_candidate(job)
        try:
            text = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            text = None
        if not text:
            raise _DropPair("candidate_empty")
        provider = str(data.get("provider") or job.candidate.partition(":")[0])
        model = str(data.get("model_served") or job.candidate.partition(":")[2])
        limit = self._s.eval_max_content_chars
        p = job.primary_sample
        cand_sample = Sample(
            response_id=job.response_id,
            team_id=p.team_id,
            route=p.route,
            provider=provider,
            model=model,
            system=None,
            messages=p.messages,
            response_text=_cap(redact_pii(str(text)), limit),
            finish_reason=((data.get("choices") or [{}])[0].get("finish_reason")),
            json_expected=p.json_expected,
            max_tokens=p.max_tokens,
            reasons=(REASON_SHADOW,),
        )
        use_judge = self._judge is not None and self._calibration_status() == "calibrated"
        scores_p = await self._score(p, use_judge=use_judge)
        scores_c = await self._score(cand_sample, use_judge=use_judge)
        shared = sorted(set(scores_p) & set(scores_c))
        if not shared:
            raise _DropPair("scorer_error")
        scores_p = {k: scores_p[k] for k in shared}
        scores_c = {k: scores_c[k] for k in shared}
        cand_cost = self._candidate_cost(data, provider, model)
        self._emit(job, p, cand_sample, scores_p, scores_c, cand_latency_ms)
        await self._write_pair(job, p, cand_sample, scores_p, scores_c, cand_latency_ms, cand_cost, use_judge)

    # -- sinks -----------------------------------------------------------------------

    def _emit(self, job, primary, cand, scores_p, scores_c, cand_latency_ms) -> None:
        m = self._metrics
        if m is None:
            return
        for arm, sample, scores in (("primary", primary, scores_p), ("candidate", cand, scores_c)):
            for name, value in scores.items():
                m.shadow_score.labels(route=job.route, arm=arm, model=sample.model, scorer=name).observe(
                    value
                )
        m.shadow_pairs_total.labels(route=job.route).inc()
        m.shadow_latency_seconds.labels(route=job.route, arm="primary").observe(
            job.primary_latency_ms / 1000.0
        )
        m.shadow_latency_seconds.labels(route=job.route, arm="candidate").observe(cand_latency_ms / 1000.0)

    async def _write_pair(
        self, job, primary, cand, scores_p, scores_c, cand_latency_ms, cand_cost, judged
    ) -> None:
        fields = {
            "ts": f"{time.time():.3f}",
            "team_id": job.team_id,
            "response_id": job.response_id,
            "route": job.route,
            "candidate": f"{cand.provider}:{cand.model}",
            "primary": f"{primary.provider}:{primary.model}",
            "rule_candidate": job.candidate,
            "scores_primary": json.dumps(scores_p, sort_keys=True),
            "scores_candidate": json.dumps(scores_c, sort_keys=True),
            "latency_ms_primary": f"{job.primary_latency_ms:.1f}",
            "latency_ms_candidate": f"{cand_latency_ms:.1f}",
            "judged": "1" if judged else "0",
        }
        if job.primary_cost_usd is not None:
            fields["cost_primary"] = repr(job.primary_cost_usd)
        if cand_cost is not None:
            fields["cost_candidate"] = repr(cand_cost)
        try:
            await self._redis.xadd(
                PAIRS_STREAM_KEY, fields, maxlen=self._s.shadow_stream_maxlen, approximate=True
            )
        except Exception:
            logger.warning("shadow pair write failed (scores kept in metrics)", exc_info=True)
            self._drop("sink_error")

    def _drop(self, reason: str) -> None:
        if self._metrics is not None:
            self._metrics.shadow_dropped_total.labels(reason=reason).inc()

    def _set_depth(self) -> None:
        if self._metrics is not None:
            self._metrics.shadow_queue_depth.set(self._queue.qsize())
