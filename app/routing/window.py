"""
Canary window counters (Phase 12b, G8): what the rollback guard reads.

Request path: `record_request()` / `record_quality()` are synchronous dict increments -- no I/O, never raise,
never block. A background flush writes the aggregated deltas to Redis as per-minute hashes
`routing:canary:win:{tier}:{run_id}:{variant}:{minute}` with a TTL a little longer than the longest window, so
every pod's traffic is summed and the gateway never depends on its own Prometheus to make a safety decision.

Latency is kept as a fixed geometric histogram (x1.12 per bucket) so p95 can be computed across pods without
shipping samples. The estimate is the bucket's upper edge: it can over-read by up to 12%, which is why the
default rollback ratio (1.3) is well above that.

Only counts live here. Never content.
"""

from __future__ import annotations

import logging
import math
import time
from collections import defaultdict
from dataclasses import dataclass, field

logger = logging.getLogger("gateway.routing.window")

_FACTOR = 1.12
_FIRST = 0.05
LAT_EDGES: list[float] = []
_e = _FIRST
while _e < 180.0:
    LAT_EDGES.append(round(_e, 4))
    _e *= _FACTOR
LAT_EDGES.append(float("inf"))
N_BUCKETS = len(LAT_EDGES)
MAX_BUFFER_KEYS = 20_000


def bucket_index(seconds: float) -> int:
    if seconds <= _FIRST:
        return 0
    i = math.ceil(math.log(seconds / _FIRST, _FACTOR))
    i = min(i, N_BUCKETS - 1)
    while i > 0 and seconds <= LAT_EDGES[i - 1]:
        i -= 1
    while i < N_BUCKETS - 1 and seconds > LAT_EDGES[i]:
        i += 1
    return i


def quantile(hist: list[int], q: float) -> float | None:
    total = sum(hist)
    if total == 0:
        return None
    target = q * total
    run = 0
    for i, c in enumerate(hist):
        run += c
        if run >= target:
            edge = LAT_EDGES[i]
            return LAT_EDGES[i - 1] if math.isinf(edge) else edge
    return None


@dataclass
class Totals:
    n: int = 0  # requests that took part (ok + error + fallback)
    err: int = 0  # error + fallback
    scored: int = 0
    bad: int = 0  # any binary heuristic scorer flagged it
    jscored: int = 0
    jbad: int = 0
    lat: list[int] = field(default_factory=lambda: [0] * N_BUCKETS)

    @property
    def n_latency(self) -> int:
        return sum(self.lat)

    @property
    def p95(self) -> float | None:
        return quantile(self.lat, 0.95)


def arm_summary(t: Totals) -> dict:
    """One arm's window as numbers a person can read. Used by the canary detail route and kept on the
    rollback record. A rate is None (not 0) when there is nothing to divide by."""
    return {
        "requests": t.n,
        "error_rate": (t.err / t.n) if t.n else None,
        "served_p95_seconds": t.p95,
        "scored": t.scored,
        "heuristic_bad_rate": (t.bad / t.scored) if t.scored else None,
        "judge_scored": t.jscored,
        "judge_bad_rate": (t.jbad / t.jscored) if t.jscored else None,
    }


def _key(tier: str, run_id: str, variant: str, minute: int) -> str:
    return f"routing:canary:win:{tier}:{run_id}:{variant}:{minute}"


class CanaryWindow:
    def __init__(self, *, redis, settings, clock=time.time) -> None:
        self._redis = redis
        self._s = settings
        self._clock = clock
        self._buf: dict[tuple[str, str, str, int], dict[str, int]] = defaultdict(lambda: defaultdict(int))
        self._task = None

    # -- request path -----------------------------------------------------------------

    def _bump(self, tier, run_id, variant, **fields: int) -> None:
        try:
            k = (tier, run_id, variant, int(self._clock() // 60))
            if k not in self._buf and len(self._buf) >= MAX_BUFFER_KEYS:
                return
            row = self._buf[k]
            for f, v in fields.items():
                row[f] += v
        except Exception:
            logger.warning("canary window record failed (ignored)", exc_info=True)

    def record_request(self, tier, run_id, variant, *, ok: bool, latency_s: float | None) -> None:
        """ok=False covers failed requests and (candidate arm) requests the candidate did not serve.
        latency_s is passed only for requests SERVED by that arm."""
        fields = {"n": 1}
        if not ok:
            fields["err"] = 1
        if latency_s is not None and ok:
            fields[f"l{bucket_index(latency_s)}"] = 1
        self._bump(tier, run_id, variant, **fields)

    def record_quality(self, tier, run_id, variant, *, bad: bool | None, judge_bad: bool | None) -> None:
        fields: dict[str, int] = {}
        if bad is not None:
            fields["scored"] = 1
            if bad:
                fields["bad"] = 1
        if judge_bad is not None:
            fields["jscored"] = 1
            if judge_bad:
                fields["jbad"] = 1
        if fields:
            self._bump(tier, run_id, variant, **fields)

    # -- flush / read -----------------------------------------------------------------

    async def flush(self) -> bool:
        if not self._buf:
            return True
        buf, self._buf = self._buf, defaultdict(lambda: defaultdict(int))
        ttl = (240 + 15) * 60
        try:
            async with self._redis.pipeline(transaction=False) as pipe:
                for (tier, run_id, variant, minute), row in buf.items():
                    key = _key(tier, run_id, variant, minute)
                    for f, v in row.items():
                        pipe.hincrby(key, f, v)
                    pipe.expire(key, ttl)
                await pipe.execute()
            return True
        except Exception:
            logger.warning("canary window flush failed (will retry)", exc_info=True)
            for k, row in buf.items():
                dst = self._buf[k]
                for f, v in row.items():
                    dst[f] += v
            return False

    async def read(self, tier: str, run_id: str, window_minutes: int) -> dict[str, Totals]:
        """Sum the last `window_minutes` minute buckets per variant. Raises on Redis errors (the guard
        needs to
        know it is blind)."""
        now_min = int(self._clock() // 60)
        out: dict[str, Totals] = {"baseline": Totals(), "candidate": Totals()}
        keys = [(v, m) for v in out for m in range(now_min - window_minutes + 1, now_min + 1)]
        async with self._redis.pipeline(transaction=False) as pipe:
            for v, m in keys:
                pipe.hgetall(_key(tier, run_id, v, m))
            rows = await pipe.execute()
        for (variant, _m), row in zip(keys, rows, strict=True):
            t = out[variant]
            for f, raw in (row or {}).items():
                v = int(raw)
                if f == "n":
                    t.n += v
                elif f == "err":
                    t.err += v
                elif f == "scored":
                    t.scored += v
                elif f == "bad":
                    t.bad += v
                elif f == "jscored":
                    t.jscored += v
                elif f == "jbad":
                    t.jbad += v
                elif f.startswith("l"):
                    t.lat[int(f[1:])] += v
        return out

    def start(self) -> None:
        import asyncio

        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="canary-window-flush")

    async def _loop(self) -> None:
        import asyncio

        while True:
            await asyncio.sleep(self._s.routing_flush_seconds)
            await self.flush()

    async def aclose(self) -> None:
        import asyncio
        import contextlib

        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self.flush()
