"""
Phase 13a: keep `gen_ai_circuit_breaker_state` current on every pod.

The breaker writes the gauge only when this process routes through a link. Circuit state is shared in
Redis, so a pod that has not used a model lately can go on reporting "closed" after another pod opened the
circuit, or "open" long after it recovered. This loop re-reads the stored state and sets the gauge.
It only reads: it never calls allow_request, which would claim the half-open probe.
"""

from __future__ import annotations

import asyncio
import logging

from app.observability.metrics import GatewayMetrics, circuit_state_to_gauge_value
from app.providers.registry import all_configured_provider_models

logger = logging.getLogger("gateway.observability.circuit_gauge")


def _pairs(metrics: GatewayMetrics, tiers_config) -> list[tuple[str, str]]:
    """Every link in a tier chain, plus anything already on the gauge (direct and canary traffic)."""
    pairs = {(p, m) for _id, p, m in all_configured_provider_models(tiers_config.all_links())}
    for family in metrics.circuit_breaker_state.collect():
        pairs.update((s.labels["provider"], s.labels["model"]) for s in family.samples)
    return sorted(pairs)


async def refresh_once(*, metrics: GatewayMetrics, circuit_breaker, tiers_config) -> None:
    for status in await circuit_breaker.list_status(_pairs(metrics, tiers_config)):
        metrics.circuit_breaker_state.labels(provider=status.provider, model=status.model).set(
            circuit_state_to_gauge_value(status.state)
        )


async def run_forever(*, metrics: GatewayMetrics, circuit_breaker, tiers_config, interval: float) -> None:
    while True:
        try:
            await refresh_once(metrics=metrics, circuit_breaker=circuit_breaker, tiers_config=tiers_config)
        except Exception:  # Redis down: keep the last values and try again
            logger.warning("circuit gauge refresh failed", exc_info=True)
        await asyncio.sleep(interval)
