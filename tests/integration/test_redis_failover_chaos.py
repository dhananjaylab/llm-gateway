"""
test_redis_failover_chaos.py

Phase 10b: kill the Redis master under live traffic against a REAL Sentinel
set and assert the gateway degrades boundedly and then recovers on its own.

fakeredis cannot test this: promotion, the Sentinel master-address handshake,
READONLY-on-demoted-master, empty script caches on the new master and pub/sub
re-subscription only exist on a real topology. The unit suite proves the
client factory and the watcher; this file is the end-to-end contract.

Needs (all from the environment, so the same test runs against the
docker-compose.ha.yml topology in CI and against any local Sentinel set):

    REDIS_SENTINELS             "host:port,host:port,host:port"
    REDIS_SENTINEL_MASTER_NAME  default "mymaster"
    CHAOS_KILL_CMD              shell command that kills the CURRENT master
    CHAOS_RESTORE_CMD           (optional) shell command that brings the old
                                master back; it must rejoin as a replica
    CHAOS_FAILOVER_BUDGET_SECONDS  default 45: max kill -> recovered time

SKIPPED when none is configured; with REQUIRE_REAL_REDIS=1 (CI) a missing
topology FAILS instead, so a green run means the chaos actually ran.

The model is: the app runs IN-PROCESS (real lifespan, real sentinel client,
real listeners) with a scripted provider, so the only moving part under test
is Redis.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import os
import subprocess
import time

import pytest
from httpx import ASGITransport, AsyncClient

from app.core import config as config_module
from app.core.team_store import TeamConfigStore
from app.providers import registry as registry_module
from tests.unit.conftest import DATA_SCIENCE_KEY, FakeAdapter

SENTINELS = os.environ.get("REDIS_SENTINELS", "")
MASTER_NAME = os.environ.get("REDIS_SENTINEL_MASTER_NAME", "mymaster")
KILL_CMD = os.environ.get("CHAOS_KILL_CMD", "")
RESTORE_CMD = os.environ.get("CHAOS_RESTORE_CMD", "")
FAILOVER_BUDGET = float(os.environ.get("CHAOS_FAILOVER_BUDGET_SECONDS", "45"))

_CONFIGURED = bool(SENTINELS and KILL_CMD)
if os.environ.get("REQUIRE_REAL_REDIS") and not _CONFIGURED:
    raise RuntimeError(
        "REQUIRE_REAL_REDIS is set but REDIS_SENTINELS / CHAOS_KILL_CMD are not: the chaos job "
        "must fail, not skip, when its topology is missing"
    )

pytestmark = pytest.mark.skipif(
    not _CONFIGURED,
    reason="needs a real Sentinel topology: set REDIS_SENTINELS and CHAOS_KILL_CMD (see docstring)",
)

GRACE_SECONDS = 3.0  # after "recovered" (new master answering) stragglers may still finish failing
# error.type values of the deliberate 503s the request path may return while Redis is unavailable.
CLEAN_REFUSALS = {"budget_check_unavailable", "auth_backend_unavailable", "org_config_unavailable"}
HEADERS = {"X-Gateway-API-Key": DATA_SCIENCE_KEY}
BODY = {"model": "openai:gpt-5.4", "messages": [{"role": "user", "content": "hi"}]}


@pytest.fixture
def sentinel_env(monkeypatch):
    for name, value in {
        "OPENAI_API_KEY": "test-openai-key",
        "ANTHROPIC_API_KEY": "test-anthropic-key",
        "GEMINI_API_KEY": "test-gemini-key",
        "OLLAMA_BASE_URL": "http://localhost:11434",
        "GATEWAY_ADMIN_KEY": "chaos-admin-key",
        "RATE_LIMIT_FAIL_OPEN": "true",
        "HEALTH_CHECK_ENABLED": "false",
        "CIRCUIT_BREAKER_FAILURE_THRESHOLD": "5",
        "CIRCUIT_BREAKER_WINDOW_SIZE": "10",
        "CIRCUIT_BREAKER_COOLDOWN_SECONDS": "60",
        "RETRY_MAX_ATTEMPTS": "3",
        "RETRY_BASE_DELAY_SECONDS": "0.01",
        "RETRY_MAX_DELAY_SECONDS": "0.05",
        "CACHE_ENABLED": "false",
        # The topology under test.
        "REDIS_MODE": "sentinel",
        "REDIS_SENTINELS": SENTINELS,
        "REDIS_SENTINEL_MASTER_NAME": MASTER_NAME,
        # Tight enough that a dead master is noticed in ~1s, not 5s x retries.
        "REDIS_SOCKET_TIMEOUT_SECONDS": "1.0",
        "REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS": "1.0",
        "REDIS_RETRY_ATTEMPTS": "2",
        "REDIS_TOPOLOGY_POLL_SECONDS": "0.2",
        "LISTENER_BACKOFF_BASE_SECONDS": "0.1",
        "LISTENER_BACKOFF_MAX_SECONDS": "1.0",
    }.items():
        monkeypatch.setenv(name, value)
    for reset in (
        config_module.reset_config_cache,
        config_module.reset_provider_settings_cache,
        config_module.reset_gateway_settings_cache,
        registry_module.reset_registry_cache,
    ):
        reset()
    yield
    for reset in (
        config_module.reset_config_cache,
        config_module.reset_provider_settings_cache,
        config_module.reset_gateway_settings_cache,
        registry_module.reset_registry_cache,
    ):
        reset()


@pytest.fixture
def restore_topology():
    """Runs even when the test fails midway: a killed master that is never
    restarted would leave the next run with no replica to promote."""
    yield
    if RESTORE_CMD:
        with contextlib.suppress(Exception):
            _sh(RESTORE_CMD)


def _where(exc: BaseException) -> str:
    """Innermost gateway frame of the exception: which code path failed."""
    import traceback

    frames = [f for f in traceback.extract_tb(exc.__traceback__) if "/app/" in f.filename.replace("\\", "/")]
    return f"{frames[-1].filename.rsplit('/app/', 1)[-1]}:{frames[-1].name}" if frames else "?"


def _sh(command: str) -> None:
    subprocess.run(command, shell=True, check=True, capture_output=True, timeout=60)


async def _until(predicate, *, timeout: float, interval: float = 0.1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = await predicate()
        if result:
            return result
        await asyncio.sleep(interval)
    return None


async def test_master_failover_under_load_degrades_boundedly_and_recovers(
    sentinel_env, restore_topology, monkeypatch
):
    from app.main import create_app

    adapter = FakeAdapter(response_text="ok")
    monkeypatch.setattr("app.api.v1_chat.resolve_model", lambda model_id: (adapter, "chaos-served"))

    app = create_app()
    kinds: collections.Counter[str] = collections.Counter()
    events: list[tuple[float, bool]] = []  # (monotonic time, got a 200)
    stop = asyncio.Event()

    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://chaos") as client:
            assert app.state.redis_topology is not None
            assert await _until(lambda: _async(app.state.redis_topology.master is not None), timeout=10), (
                "watcher never discovered a master"
            )
            old_master = app.state.redis_topology.master

            async def has_replica() -> bool:
                info = await app.state.redis.info("replication")
                return info.get("role") == "master" and int(info.get("connected_slaves", 0)) >= 1

            assert await _until(has_replica, timeout=30), (
                "precondition: the master has no connected replica to promote"
            )
            assert (await client.get("/readyz")).status_code == 200
            # The load must not be throttled by the team's own demo limits: a 429
            # storm would make the post-recovery assertions meaningless.
            original = await app.state.team_store.get_team("data-science", use_cache=False)
            assert original is not None
            try:
                await app.state.team_store.update_team(
                    "data-science", {"rpm_cap": 1_000_000, "tpm_cap": 1_000_000_000}
                )

                async def worker() -> None:
                    while not stop.is_set():
                        try:
                            resp = await asyncio.wait_for(
                                client.post("/v1/chat/completions", json=BODY, headers=HEADERS), timeout=15
                            )
                            events.append((time.monotonic(), resp.status_code == 200))
                            if resp.status_code != 200:
                                try:
                                    body = resp.json()
                                    kinds[
                                        f"{resp.status_code} {body.get('detail', body)['error']['type']}"
                                    ] += 1
                                except Exception:
                                    kinds[f"{resp.status_code} unparseable-body"] += 1
                        except Exception as exc:
                            events.append((time.monotonic(), False))
                            kinds[f"exception {type(exc).__name__} at {_where(exc)}"] += 1
                        await asyncio.sleep(0.02)

                workers = [asyncio.create_task(worker()) for _ in range(4)]
                try:
                    await asyncio.sleep(1.5)  # steady state before the kill
                    assert events and all(ok for _t, ok in events), "traffic must be clean BEFORE the kill"

                    t_kill = time.monotonic()
                    _sh(KILL_CMD)

                    # --- recovery: Sentinel elects a new master, the client follows ---
                    async def recovered() -> bool:
                        topo = app.state.redis_topology
                        if topo.failovers < 1 or topo.master == old_master:
                            return False
                        try:
                            return (
                                bool(await app.state.redis.ping())
                                and (await client.get("/readyz")).status_code == 200
                            )
                        except Exception:
                            return False

                    assert await _until(recovered, timeout=FAILOVER_BUDGET), (
                        f"no recovery within {FAILOVER_BUDGET}s of killing the master"
                    )
                    t_recovered = time.monotonic()
                    await asyncio.sleep(GRACE_SECONDS + 2.0)  # post-recovery soak, still under load
                finally:
                    stop.set()
                    await asyncio.gather(*workers, return_exceptions=True)

                # (0) DEGRADED CLEANLY: while Redis is electing a master the gateway may refuse
                # requests, but only with a deliberate, retryable 503 -- never an escaped
                # exception / unhandled 500. (The budget ledger fails CLOSED by design since
                # Phase 2, so some 503s are expected; they are not a bug.)
                unclean = {k: n for k, n in kinds.items() if k.split(" ", 1)[1] not in CLEAN_REFUSALS}
                assert not unclean, f"unhandled Redis errors escaped the request path: {unclean}"

                # (1) bounded: every failure sits inside [kill, recovered + grace]; clean afterwards.
                grace = GRACE_SECONDS
                failures = [t for t, ok in events if not ok]
                assert all(t_kill <= t <= t_recovered + grace for t in failures), (
                    "request failures outside the failover window: offsets(s) vs kill="
                    f"{[round(t - t_kill, 1) for t in failures if not t_kill <= t <= t_recovered + grace]} "
                    f"recovered_at={t_recovered - t_kill:.1f}s kinds={dict(kinds)}"
                )
                after = [ok for t, ok in events if t > t_recovered + grace]
                assert after and all(after), "traffic must be fully healthy once recovered"
                assert t_recovered - t_kill <= FAILOVER_BUDGET
                print(  # visible with -s / in the CI log
                    f"\n[chaos] recovered {t_recovered - t_kill:.1f}s after kill; "
                    f"{len(failures)} failed of {len(events)} requests; "
                    f"failure kinds={dict(kinds)}"
                )

                # Operators were told: counter + new address.
                metrics = app.state.metrics
                assert metrics.redis_failovers_total._value.get() >= 1
                assert app.state.redis_topology.master != old_master

                # (2) the limiter is writing to the NEW master again (not stuck on local buckets).
                for _ in range(3):
                    assert (
                        await client.post("/v1/chat/completions", json=BODY, headers=HEADERS)
                    ).status_code == 200
                after_keys = {k async for k in app.state.redis.scan_iter(match="rl:*")}
                assert after_keys, "limiter state never re-established on the promoted master"

                # (3) config reload still works: the listener re-subscribed to the new master.
                team_store: TeamConfigStore = app.state.team_store
                assert await team_store.get_team("data-science") is not None  # primes the cache
                assert "data-science" in team_store._cache

                async def invalidated() -> bool:
                    await app.state.redis.publish(TeamConfigStore.CONFIG_CHANGE_CHANNEL, "data-science")
                    return "data-science" not in team_store._cache

                assert await _until(invalidated, timeout=10), "config-change event never reached the listener"
                statuses = app.state.listener_status
                assert all(s.connected for s in statuses.values()), "a listener is still disconnected"
                assert sum(s.reconnects for s in statuses.values()) >= 1

                # (4) breaker state re-establishes: a failing link opens its circuit again.
                failing = FakeAdapter(always_fail=True, retryable=True, error_type="timeout")
                working = FakeAdapter(response_text="from the fallback")

                def _resolve(model_id: str):
                    if model_id == "openai:gpt-5.6-sol":
                        return failing, "chaos-breaker-served"
                    if model_id == "anthropic:claude-sonnet-5":
                        return working, "chaos-fallback-served"
                    return adapter, "chaos-served"

                monkeypatch.setattr("app.api.v1_chat.resolve_model", _resolve)
                await team_store.update_team("data-science", {"allowed_models": ["tier-1-reasoning"]})
                tier_body = {"model": "tier-1-reasoning", "messages": [{"role": "user", "content": "hi"}]}
                for _ in range(5):
                    assert (
                        await client.post("/v1/chat/completions", json=tier_body, headers=HEADERS)
                    ).status_code == 200
                status = await app.state.circuit_breaker.get_status(
                    provider="fake", model="chaos-breaker-served"
                )
                assert status.state == "open"
                calls = failing.call_count
                assert (
                    await client.post("/v1/chat/completions", json=tier_body, headers=HEADERS)
                ).status_code == 200
                assert failing.call_count == calls, "an open circuit must skip the failing provider"
            finally:
                # Leave the demo team as we found it, on whichever node is master now.
                with contextlib.suppress(Exception):
                    await app.state.team_store.update_team(
                        "data-science",
                        {
                            "rpm_cap": original.rpm_cap,
                            "tpm_cap": original.tpm_cap,
                            "allowed_models": original.allowed_models,
                        },
                    )


async def _async(value):
    return value
