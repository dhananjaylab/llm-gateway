"""
Phase 10d: in-cluster load generator for the kind smoke test.

Prints ONE JSON line per logical request to stdout; the test reads them with
`kubectl logs` and slices them by wall-clock window (the runner and the kind
nodes share a clock, so epoch seconds are comparable).

A logical request retries like a well-behaved client of THIS gateway: a 503
(draining, or a clean dependency refusal) and a transport error are retried up
to MAX_ATTEMPTS times, honouring Retry-After (capped). Anything else (4xx, 5xx
other than 503) is final immediately -- a 401/429/500 during a rollout is a real
bug, not something a client should paper over.

Two numbers matter and both are logged:
  ok        the request finally succeeded (what the user-visible SLO sees)
  attempts  how many tries it took (>1 means the first attempt hit a draining
            or departing pod, which the retry absorbed)

Stdlib + httpx only, so the gateway image can run it unchanged.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time

import httpx

MAX_ATTEMPTS = int(os.environ.get("MAX_ATTEMPTS", "3"))
RETRY_AFTER_CAP_SECONDS = 1.0
REQUEST_TIMEOUT_SECONDS = float(os.environ.get("REQUEST_TIMEOUT_SECONDS", "10"))


def _retry_delay(resp: httpx.Response | None) -> float:
    if resp is not None:
        raw = resp.headers.get("retry-after")
        if raw:
            try:
                return min(max(float(raw), 0.0), RETRY_AFTER_CAP_SECONDS)
            except ValueError:
                pass
    return 0.2


async def run_request(
    client: httpx.AsyncClient, url: str, headers: dict, body: dict, *, sleep=asyncio.sleep
) -> dict:
    """One logical request. Returns the record that gets logged."""
    started = time.time()
    attempts = 0
    status: int | None = None
    error: str | None = None
    ok = False
    while attempts < MAX_ATTEMPTS:
        attempts += 1
        resp: httpx.Response | None = None
        try:
            resp = await client.post(url, headers=headers, json=body, timeout=REQUEST_TIMEOUT_SECONDS)
            status = resp.status_code
            error = None
        except httpx.TransportError as exc:
            status = None
            error = type(exc).__name__
        if status == 200:
            ok = True
            break
        retryable = error is not None or status == 503
        if not retryable or attempts >= MAX_ATTEMPTS:
            break
        await sleep(_retry_delay(resp))
    return {
        "t": round(started, 3),
        "ok": ok,
        "attempts": attempts,
        "status": status,
        "err": error,
        "lat_ms": round((time.time() - started) * 1000, 1),
    }


async def _worker(client: httpx.AsyncClient, url: str, headers: dict, body: dict, period: float) -> None:
    while True:
        loop_start = time.monotonic()
        record = await run_request(client, url, headers, body)
        print(json.dumps(record), flush=True)
        await asyncio.sleep(max(0.0, period - (time.monotonic() - loop_start)))


async def main() -> None:
    url = os.environ["TARGET_URL"]
    headers = {"X-Gateway-API-Key": os.environ["API_KEY"], "Content-Type": "application/json"}
    body = {
        "model": os.environ.get("MODEL", "tier-1-reasoning"),
        "messages": [{"role": "user", "content": "ping"}],
    }
    workers = int(os.environ.get("WORKERS", "8"))
    rps = float(os.environ.get("RPS", "25"))
    period = workers / rps
    print(
        json.dumps({"event": "loadgen-start", "t": round(time.time(), 3), "workers": workers, "rps": rps}),
        flush=True,
    )
    limits = httpx.Limits(max_connections=workers * 2)
    async with httpx.AsyncClient(limits=limits) as client:
        await asyncio.gather(*[_worker(client, url, headers, body, period) for _ in range(workers)])


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
