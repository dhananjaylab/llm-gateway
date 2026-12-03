"""
test_redis_ha.py

Phase 10b unit contract (fakeredis; the real-Sentinel behaviour is proven by
tests/integration/test_redis_failover_chaos.py):

- REDIS_MODE / REDIS_SENTINELS settings, parsing and fail-fast validation
- the client factory: standalone is unchanged, sentinel mode builds a
  master-following client with SEPARATE sentinel/data credentials
- the master-change watcher (baseline, change counted once, tolerant of
  discovery errors)
- stale-if-error for the API-key lookup and org config: served ONLY when
  Redis is unreachable and only within the window; revocation is immediate
  while Redis answers; no stale copy -> a clean 503, never an escaped error
"""

from __future__ import annotations

import asyncio
import time

import fakeredis
import pytest
from fastapi import HTTPException
from redis import exceptions as redis_exceptions
from redis.asyncio.sentinel import Sentinel

from app.core import config as config_module
from app.core.auth import hash_api_key, resolve_team
from app.core.config import GatewaySettings, OrgConfig, TeamConfig
from app.core.org_store import OrgBackendUnavailable, OrgConfigStore
from app.core.redis_client import build_redis_connection, parse_sentinel_hosts
from app.core.team_store import AuthBackendUnavailable, TeamConfigStore, _key_index_key
from app.lifecycle.redis_topology import TopologyStatus, watch_master
from app.observability.metrics import build_metrics

# -- settings -----------------------------------------------------------------


def test_defaults_keep_standalone_behaviour():
    s = GatewaySettings()
    assert s.redis_mode == "standalone"
    assert s.redis_retry_attempts is None
    assert s.config_stale_if_error_seconds == 300.0


def test_sentinel_mode_without_sentinels_fails_at_startup():
    with pytest.raises(ValueError, match="REDIS_SENTINELS"):
        GatewaySettings(redis_mode="sentinel", redis_sentinels="  ")


def test_unknown_mode_is_rejected():
    with pytest.raises(ValueError):
        GatewaySettings(redis_mode="cluster")


def test_env_vars_reach_the_settings(monkeypatch):
    for k, v in {
        "REDIS_MODE": "Sentinel",
        "REDIS_SENTINELS": "a:26379,b:26379,c:26379",
        "REDIS_SENTINEL_MASTER_NAME": "prod-master",
        "REDIS_SENTINEL_PASSWORD": "sp",
        "REDIS_PASSWORD": "dp",
        "REDIS_DB": "3",
        "REDIS_RETRY_ATTEMPTS": "2",
        "REDIS_TOPOLOGY_POLL_SECONDS": "1.5",
        "CONFIG_STALE_IF_ERROR_SECONDS": "60",
    }.items():
        monkeypatch.setenv(k, v)
    config_module.reset_gateway_settings_cache()
    try:
        s = config_module.get_gateway_settings()
    finally:
        config_module.reset_gateway_settings_cache()
    assert (s.redis_mode, s.redis_sentinel_master_name, s.redis_db) == ("sentinel", "prod-master", 3)
    assert (s.redis_sentinel_password, s.redis_password, s.redis_retry_attempts) == ("sp", "dp", 2)
    assert (s.redis_topology_poll_seconds, s.config_stale_if_error_seconds) == (1.5, 60.0)


# -- parsing ------------------------------------------------------------------


def test_parse_sentinel_hosts():
    assert parse_sentinel_hosts("a:26379, b:1 ,,c:65535") == [("a", 26379), ("b", 1), ("c", 65535)]


@pytest.mark.parametrize("bad", ["", " , ", "a", "a:", ":1", "a:x", "a:0", "a:70000", "a:26379,b"])
def test_parse_sentinel_hosts_rejects_garbage(bad):
    with pytest.raises(ValueError):
        parse_sentinel_hosts(bad)


# -- factory --------------------------------------------------------------------


async def test_standalone_factory_is_the_pre_10b_client():
    conn = build_redis_connection(GatewaySettings(redis_url="redis://localhost:6399/2"))
    try:
        assert conn.mode == "standalone" and conn.sentinel is None
        kwargs = conn.client.connection_pool.connection_kwargs
        assert kwargs["decode_responses"] is True and kwargs["db"] == 2
    finally:
        await conn.aclose()


async def test_sentinel_factory_builds_a_master_following_client():
    conn = build_redis_connection(
        GatewaySettings(
            redis_mode="sentinel",
            redis_sentinels="s1:26379,s2:26379,s3:26379",
            redis_sentinel_master_name="prod-master",
            redis_password="data-secret",
            redis_sentinel_password="sentinel-secret",
            redis_db=4,
            redis_retry_attempts=2,
        )
    )
    try:
        assert conn.mode == "sentinel" and isinstance(conn.sentinel, Sentinel)
        assert conn.master_name == "prod-master"
        assert [n.connection_pool.connection_kwargs["host"] for n in conn.sentinel.sentinels] == [
            "s1",
            "s2",
            "s3",
        ]
        data = conn.client.connection_pool.connection_kwargs
        assert data["decode_responses"] is True  # every consumer expects str, not bytes
        assert data["password"] == "data-secret" and data["db"] == 4
        # Credentials are NOT cross-sent: sentinels get the sentinel password only.
        for node in conn.sentinel.sentinels:
            assert node.connection_pool.connection_kwargs.get("password") == "sentinel-secret"
        assert data["retry"]._retries == 2
    finally:
        await conn.aclose()


async def test_sentinel_factory_without_passwords_sends_none():
    conn = build_redis_connection(GatewaySettings(redis_mode="sentinel", redis_sentinels="s1:26379"))
    try:
        assert not conn.client.connection_pool.connection_kwargs.get("password")
        assert not conn.sentinel.sentinels[0].connection_pool.connection_kwargs.get("password")
    finally:
        await conn.aclose()


# -- topology watcher -------------------------------------------------------------


async def _run_watcher(script, *, metrics=None):
    """Feed `script` (addresses or exceptions) to the watcher, one per poll."""
    status = TopologyStatus()
    items = iter(script)
    done = asyncio.Event()

    async def discover():
        try:
            item = next(items)
        except StopIteration:
            done.set()
            await asyncio.sleep(60)
        if isinstance(item, Exception):
            raise item
        return item

    task = asyncio.create_task(
        watch_master(discover=discover, interval_seconds=0.001, status=status, metrics=metrics)
    )
    await asyncio.wait_for(done.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    return status


async def test_first_discovery_is_a_baseline_not_a_failover():
    metrics = build_metrics()
    status = await _run_watcher([("10.0.0.1", 6379)] * 3, metrics=metrics)
    assert status.master == ("10.0.0.1", 6379) and status.failovers == 0
    assert metrics.redis_failovers_total._value.get() == 0


async def test_a_changed_master_is_counted_exactly_once():
    metrics = build_metrics()
    a, b = ("10.0.0.1", 6379), ("10.0.0.2", 6379)
    status = await _run_watcher([a, a, b, b, b], metrics=metrics)
    assert status.master == b and status.failovers == 1
    assert metrics.redis_failovers_total._value.get() == 1


async def test_discovery_errors_neither_crash_nor_count():
    a, b = ("10.0.0.1", 6379), ("10.0.0.2", 6379)
    err = redis_exceptions.ConnectionError("no master during election")
    status = await _run_watcher([a, err, err, b])
    assert status.failovers == 1 and status.master == b and status.last_error is None
    status = await _run_watcher([a, err])
    assert status.master == a and status.failovers == 0 and "ConnectionError" in status.last_error


# -- stale-if-error: API key lookup ------------------------------------------------


class _Flaky:
    """Wraps a real (fake) redis and raises ConnectionError on demand."""

    def __init__(self, real):
        self._real = real
        self.down = False

    def __getattr__(self, name):
        attr = getattr(self._real, name)
        if name == "pipeline" or not callable(attr):
            return attr  # sync API: used only while seeding, with Redis up

        async def call(*a, **k):
            if self.down:
                raise redis_exceptions.ConnectionError("master is gone")
            return await attr(*a, **k)

        return call


@pytest.fixture
def flaky():
    return _Flaky(fakeredis.FakeAsyncRedis(decode_responses=True, version=(8, 0, 0)))


async def _seed_team(store: TeamConfigStore, key_hash: str = "sha256:k1"):
    team = TeamConfig(team_id="ds", api_key_hash=key_hash, allowed_models=["openai:gpt-5.4"])
    await store._write_team(team)
    return team


async def test_stale_auth_is_served_only_while_redis_is_down(flaky):
    store = TeamConfigStore(flaky, stale_if_error_seconds=300)
    metrics = build_metrics()
    store.bind_metrics(metrics)
    await _seed_team(store)
    assert (await store.team_by_api_key_hash("sha256:k1")).team_id == "ds"  # verified while up

    flaky.down = True
    store.invalidate(None)  # even a fully invalidated cache must not erase the stale copy
    assert (await store.team_by_api_key_hash("sha256:k1")).team_id == "ds"
    assert metrics.config_stale_served_total.labels(store="auth")._value.get() == 1


async def test_unknown_key_during_an_outage_is_a_503_not_a_leak(flaky):
    store = TeamConfigStore(flaky, stale_if_error_seconds=300)
    await _seed_team(store)
    flaky.down = True
    with pytest.raises(AuthBackendUnavailable):
        await store.team_by_api_key_hash("sha256:never-seen")


async def test_stale_auth_expires_after_the_window(flaky, monkeypatch):
    store = TeamConfigStore(flaky, stale_if_error_seconds=10)
    await _seed_team(store)
    await store.team_by_api_key_hash("sha256:k1")
    flaky.down = True
    base = time.monotonic()
    monkeypatch.setattr("app.core.team_store.time.monotonic", lambda: base + 11)
    with pytest.raises(AuthBackendUnavailable):
        await store.team_by_api_key_hash("sha256:k1")


async def test_revocation_is_immediate_while_redis_answers(flaky):
    store = TeamConfigStore(flaky, stale_if_error_seconds=300)
    await _seed_team(store)
    await store.team_by_api_key_hash("sha256:k1")  # remembered
    await flaky._real.delete(_key_index_key("sha256:k1"))  # revoked while Redis is healthy
    assert await store.team_by_api_key_hash("sha256:k1") is None
    flaky.down = True  # ...and a later outage must NOT resurrect it
    with pytest.raises(AuthBackendUnavailable):
        await store.team_by_api_key_hash("sha256:k1")


async def test_window_zero_disables_stale_serving(flaky):
    store = TeamConfigStore(flaky)  # default: off
    await _seed_team(store)
    await store.team_by_api_key_hash("sha256:k1")
    flaky.down = True
    with pytest.raises(AuthBackendUnavailable):
        await store.team_by_api_key_hash("sha256:k1")


async def test_non_connectivity_errors_are_not_swallowed(flaky):
    store = TeamConfigStore(flaky, stale_if_error_seconds=300)

    async def boom(*_a, **_k):
        raise redis_exceptions.ResponseError("WRONGTYPE")

    flaky._real.get = boom
    with pytest.raises(redis_exceptions.ResponseError):
        await store.team_by_api_key_hash("sha256:k1")


async def test_resolve_team_maps_unavailable_to_503_with_retry_after(flaky):
    store = TeamConfigStore(flaky)
    flaky.down = True

    class _Req:
        class app:
            class state:
                team_store = store

    with pytest.raises(HTTPException) as info:
        await resolve_team(_Req, x_gateway_api_key="raw-key")
    assert info.value.status_code == 503
    assert info.value.headers["Retry-After"] == "1"
    assert info.value.detail["error"]["type"] == "auth_backend_unavailable"
    assert hash_api_key("raw-key").startswith("sha256:")


# -- stale-if-error: org config ------------------------------------------------------


async def test_org_config_stale_if_error_and_never_confused_with_missing(flaky):
    store = OrgConfigStore(flaky, stale_if_error_seconds=300)
    metrics = build_metrics()
    store.bind_metrics(metrics)
    await store._write_org(OrgConfig(org_id="acme", rpm_cap=10, tpm_cap=1000, budget_cap_usd=5.0))
    assert (await store.get_org("acme")).rpm_cap == 10

    flaky.down = True
    assert (await store.get_org("acme", use_cache=False)).rpm_cap == 10  # stale copy
    assert metrics.config_stale_served_total.labels(store="org")._value.get() == 1
    # An org never read before is NOT "None" (which would skip org enforcement): it is an error.
    with pytest.raises(OrgBackendUnavailable):
        await store.get_org("other", use_cache=False)


async def test_org_stale_disabled_by_default(flaky):
    store = OrgConfigStore(flaky)
    await store._write_org(OrgConfig(org_id="acme", rpm_cap=10, tpm_cap=1000, budget_cap_usd=5.0))
    await store.get_org("acme", use_cache=False)
    flaky.down = True
    with pytest.raises(OrgBackendUnavailable):
        await store.get_org("acme", use_cache=False)
