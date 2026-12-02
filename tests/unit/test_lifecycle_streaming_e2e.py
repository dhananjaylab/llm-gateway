"""
test_lifecycle_streaming_e2e.py

Phase 10a: the drain deadline against the REAL /v1/chat/completions
streaming path (not a toy ASGI app). The risk this guards: the clean abort
cancels the request task, and that cancellation must unwind through
v1_chat's stream generator the same way a client disconnect does -- without
hanging, leaking the in-flight count, or skipping Phase 7's partial billing.
"""

from __future__ import annotations

import asyncio
import contextlib
import json

from app.core.pricing import ModelPricing
from app.core.schema import UnifiedStreamChunk
from tests.unit.conftest import DATA_SCIENCE_KEY, FakeAdapter, running_app_client


class _HangsAfterFirstChunk(FakeAdapter):
    """Streams one real chunk, then stalls -- a long-running generation."""

    async def stream(self, payload, *, request, provider_model):
        self.call_count += 1
        yield UnifiedStreamChunk(
            id="drain-e2e", provider=self.provider_name, model_served=provider_model, delta="partial"
        )
        await asyncio.sleep(30)
        yield UnifiedStreamChunk(  # pragma: no cover - never reached
            id="drain-e2e", provider=self.provider_name, model_served=provider_model, delta="never"
        )


async def test_open_stream_at_drain_deadline_ends_cleanly_and_partial_content_is_still_billed(
    app, monkeypatch, admin_headers
):
    primary = _HangsAfterFirstChunk()

    def _resolve(model_id: str):
        if model_id == "openai:gpt-5.6-sol":
            return primary, "gpt-5.6-sol-served"
        raise AssertionError(f"unexpected model {model_id}")

    monkeypatch.setattr("app.api.v1_chat.resolve_model", _resolve)

    async with running_app_client(app) as client:
        await app.state.team_store.update_team("data-science", {"allowed_models": ["tier-1-reasoning"]})
        app.state.pricing["fake:gpt-5.6-sol-served"] = ModelPricing(
            input_per_million=2.0, output_per_million=10.0
        )
        spend_before = (await client.get("/admin/budgets/data-science", headers=admin_headers)).json()[
            "spend_usd"
        ]

        async def read_stream():
            async with client.stream(
                "POST",
                "/v1/chat/completions",
                json={
                    "model": "tier-1-reasoning",
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True,
                },
                headers={"X-Gateway-API-Key": DATA_SCIENCE_KEY},
            ) as resp:
                return resp.status_code, (await resp.aread()).decode()

        task = asyncio.create_task(read_stream())
        for _ in range(200):
            if app.state.drain.in_flight == 1:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)  # first chunk has been delivered

        app.state.drain.begin_drain(timeout_seconds=0.2)
        status, text = await asyncio.wait_for(task, 5.0)

        assert status == 200
        assert "partial" in text
        assert "never" not in text
        frame = text[text.index("event: error") :]
        assert json.loads(frame.split("data: ", 1)[1].strip())["error"]["type"] == "gateway_shutting_down"

        assert app.state.drain.in_flight == 0
        assert app.state.drain.aborted_total == 1
        await app.state.drain.wait_background(2.0)  # billing is handed off, not awaited in place

        # The admin API correctly refuses new requests while draining, so read
        # spend straight from the enforcer (same source the admin route uses).
        team = await app.state.team_store.get_team("data-science", use_cache=False)
        spend_after = (await app.state.budget_enforcer.precheck(team)).spend_usd
        assert spend_after > spend_before, "content already delivered to the client must still be billed"

        # A drain abort is server-caused: it must count as a bad event for
        # the availability SLO ("streaming_error"), not as a plain 200.
        sample = app.state.metrics.requests_total.labels(
            team_id="data-science", provider="fake", model="gpt-5.6-sol-served", status="streaming_error"
        )
        assert sample._value.get() == 1


async def test_client_cancellation_mid_stream_is_billed_too(app, monkeypatch, admin_headers):
    """Same gap, no drain involved: the request task is cancelled while the
    provider is between chunks (what Starlette does on a client disconnect
    the `is_disconnected()` poll never gets a chance to see). Billing must
    still happen, the cancellation must still propagate, and it is NOT a
    "streaming_error" (the client chose to leave)."""
    primary = _HangsAfterFirstChunk()
    monkeypatch.setattr(
        "app.api.v1_chat.resolve_model",
        lambda model_id: (primary, "gpt-5.6-sol-served"),
    )

    async with running_app_client(app) as client:
        await app.state.team_store.update_team("data-science", {"allowed_models": ["tier-1-reasoning"]})
        app.state.pricing["fake:gpt-5.6-sol-served"] = ModelPricing(
            input_per_million=2.0, output_per_million=10.0
        )
        team = await app.state.team_store.get_team("data-science", use_cache=False)
        spend_before = (await app.state.budget_enforcer.precheck(team)).spend_usd

        async def read_stream():
            async with client.stream(
                "POST",
                "/v1/chat/completions",
                json={
                    "model": "tier-1-reasoning",
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True,
                },
                headers={"X-Gateway-API-Key": DATA_SCIENCE_KEY},
            ) as resp:
                await resp.aread()

        task = asyncio.create_task(read_stream())
        for _ in range(200):
            if app.state.drain.in_flight == 1:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

        assert app.state.drain.in_flight == 0
        await app.state.drain.wait_background(2.0)
        spend_after = (await app.state.budget_enforcer.precheck(team)).spend_usd
        assert spend_after > spend_before
        bad = app.state.metrics.requests_total.labels(
            team_id="data-science", provider="fake", model="gpt-5.6-sol-served", status="streaming_error"
        )
        assert bad._value.get() == 0
