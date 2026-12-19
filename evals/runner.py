"""
Runs suites against a live gateway and the mock providers.

Side effects on the target, all undone in `finally`:
  * the eval team's rpm/tpm caps are raised (the demo team's 100 rpm would 429 the run);
  * for suites that need the cache, the team's `semantic_cache_enabled` flag is turned on;
  * chaos rules set for a case are cleared when the case ends, pass or fail.

Capability gating: a suite whose `requires` are not all available is SKIPPED, not
failed, unless the capability was listed in `required_capabilities`, in which case
the run refuses to start (a CI job that must exercise the cache cannot go green by
silently skipping it).
"""

from __future__ import annotations

import contextlib
import json
import time
import uuid
from dataclasses import dataclass, field

import httpx

from evals.checks import Failure, Observation, evaluate
from evals.schema import UPSTREAM_KEYS, Case, Suite, SuiteError, substitute

RAISED_CAP = 1_000_000
RAISED_TPM = 1_000_000_000


class RunnerError(RuntimeError):
    """The run cannot start or continue (configuration or connectivity), as opposed to a case failing."""


@dataclass
class RunConfig:
    team_id: str = "data-science"
    admin_key: str = ""
    declared_capabilities: frozenset[str] = frozenset()
    required_capabilities: frozenset[str] = frozenset()
    wait_circuits_seconds: float = 60.0
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    request_timeout: float = 30.0


@dataclass
class StepResult:
    index: int
    passed: bool
    failures: list[Failure]
    summary: dict


@dataclass
class CaseResult:
    id: str
    suite: str
    status: str  # pass | fail | skip
    reason: str = ""
    steps: list[StepResult] = field(default_factory=list)
    duration_ms: float = 0.0


@dataclass
class RunResult:
    run_id: str
    capabilities: list[str]
    results: list[CaseResult]
    duration_s: float = 0.0


def _lower(headers: httpx.Headers) -> dict[str, str]:
    return {k.lower(): v for k, v in headers.items()}


class Runner:
    def __init__(self, config: RunConfig, gateway: httpx.AsyncClient, mock: httpx.AsyncClient) -> None:
        self.cfg = config
        self.gw = gateway
        self.mock = mock
        self._admin = {"X-Gateway-Admin-Key": config.admin_key}

    # ---------------------------------------------------------- environment

    async def _detect_capabilities(self) -> set[str]:
        caps = set(self.cfg.declared_capabilities)
        try:
            resp = await self.mock.get("/_requests", params={"limit": 1})
            if resp.status_code == 200 and "latest_seq" in resp.json():
                caps.add("request_recorder")
        except (httpx.HTTPError, ValueError):
            pass
        return caps

    async def _preflight(self) -> None:
        try:
            ready = await self.gw.get("/readyz")
            mock_ok = await self.mock.get("/healthz")
        except httpx.HTTPError as exc:
            raise RunnerError(f"cannot reach the gateway or the mock providers: {exc}") from exc
        if ready.status_code != 200:
            raise RunnerError(f"gateway /readyz returned {ready.status_code}")
        if mock_ok.status_code != 200:
            raise RunnerError(f"mock providers /healthz returned {mock_ok.status_code}")
        if not self.cfg.admin_key:
            raise RunnerError("an admin key is required (--admin-key or GATEWAY_ADMIN_KEY)")
        await self._wait_for_closed_circuits()

    async def _wait_for_closed_circuits(self) -> None:
        """Open circuits from an earlier run would silently reroute 'primary' cases to a secondary."""
        deadline = time.monotonic() + self.cfg.wait_circuits_seconds
        while True:
            resp = await self.gw.get("/admin/circuits", headers=self._admin)
            if resp.status_code != 200:
                raise RunnerError(f"/admin/circuits returned {resp.status_code}: is the admin key right?")
            open_now = [f"{c['provider']}:{c['model']}" for c in resp.json() if c.get("state") != "closed"]
            if not open_now:
                return
            if time.monotonic() >= deadline:
                raise RunnerError(
                    f"circuits still not closed after {self.cfg.wait_circuits_seconds:.0f}s: {open_now}. "
                    "Wait for the cooldown or restart the gateway; results would be meaningless otherwise."
                )
            await _sleep(2.0)

    async def _team_limits(self) -> dict:
        resp = await self.gw.get(f"/admin/limits/{self.cfg.team_id}", headers=self._admin)
        if resp.status_code != 200:
            raise RunnerError(f"cannot read team {self.cfg.team_id!r}: HTTP {resp.status_code}")
        return resp.json()

    async def _patch_team(self, body: dict) -> None:
        resp = await self.gw.patch(f"/admin/limits/{self.cfg.team_id}", headers=self._admin, json=body)
        if resp.status_code != 200:
            raise RunnerError(
                f"cannot update team {self.cfg.team_id!r} ({body}): HTTP {resp.status_code} {resp.text[:200]}"
            )

    # ----------------------------------------------------------------- steps

    async def _latest_upstream_seq(self) -> int:
        resp = await self.mock.get("/_requests", params={"limit": 1})
        return int(resp.json()["latest_seq"])

    async def _upstream_text_since(self, seq: int) -> str:
        resp = await self.mock.get("/_requests", params={"since_seq": seq, "limit": 200})
        return "\n".join(json.dumps(e["payload"], sort_keys=True) for e in resp.json()["requests"])

    async def _run_step(self, suite: Suite, case: Case, index: int, mapping: dict[str, str]) -> StepResult:
        step = case.steps[index]
        step_expect = substitute(step.expect, mapping)
        request = {
            **substitute(suite.defaults.get("request") or {}, mapping),
            **substitute(step.request, mapping),
        }
        model = step.model or suite.defaults.get("model")
        api_key = step.api_key if step.api_key_set else suite.defaults.get("api_key")
        body = {"model": model, **request}
        headers = {"Content-Type": "application/json"}
        if api_key is not None:
            headers["X-Gateway-API-Key"] = api_key

        needs_upstream = bool(set(step_expect) & UPSTREAM_KEYS)
        seq = await self._latest_upstream_seq() if needs_upstream else 0
        started = time.perf_counter()
        try:
            resp = await self.gw.post(
                "/v1/chat/completions", headers=headers, json=body, timeout=self.cfg.request_timeout
            )
            latency_ms = (time.perf_counter() - started) * 1000
            try:
                parsed = resp.json()
            except ValueError:
                parsed = None
            obs = Observation(
                status=resp.status_code,
                headers=_lower(resp.headers),
                body=parsed,
                latency_ms=latency_ms,
                upstream_text=await self._upstream_text_since(seq) if needs_upstream else None,
            )
        except httpx.HTTPError as exc:
            obs = Observation(status=None, transport_error=f"{type(exc).__name__}: {exc}")
        failures = evaluate(step_expect, obs)
        summary = {
            "status": obs.status,
            "served_model": obs.headers.get("x-gateway-served-model"),
            "cache": "hit" if obs.headers.get("x-gateway-cache") == "hit" else "miss",
            "latency_ms": round(obs.latency_ms, 1),
        }
        return StepResult(index=index, passed=not failures, failures=failures, summary=summary)

    async def _run_case(self, suite: Suite, case: Case, mapping: dict[str, str]) -> CaseResult:
        started = time.perf_counter()
        steps: list[StepResult] = []
        status, reason = "pass", ""
        try:
            for rule in case.chaos:
                payload = {"error_rate": 1.0, **substitute(rule, mapping)}
                payload.setdefault("model", "*")
                resp = await self.mock.post("/_chaos/config", json=payload)
                if resp.status_code != 200:
                    raise RunnerError(f"mock rejected chaos rule {payload}: HTTP {resp.status_code}")
            for i in range(len(case.steps)):
                result = await self._run_step(suite, case, i, mapping)
                steps.append(result)
                if not result.passed:
                    status = "fail"
                    break  # later steps depend on earlier ones (e.g. a cache hit needs the first miss)
        except (RunnerError, httpx.HTTPError) as exc:
            status, reason = "fail", f"harness error: {exc}"
        finally:
            if case.chaos:
                # a failure here surfaces in the next case; the run-level cleanup tries again
                with contextlib.suppress(httpx.HTTPError):
                    await self.mock.post("/_chaos/reset")
        return CaseResult(
            id=case.id,
            suite=suite.name,
            status=status,
            reason=reason,
            steps=steps,
            duration_ms=round((time.perf_counter() - started) * 1000, 1),
        )

    # ------------------------------------------------------------------- run

    async def run(self, suites: list[Suite], *, only: set[str] | None = None) -> RunResult:
        started = time.perf_counter()
        caps = await self._detect_capabilities()
        missing_required = sorted(self.cfg.required_capabilities - caps)
        if missing_required:
            raise RunnerError(
                f"required capabilities not available: {missing_required} (have {sorted(caps)})"
            )
        await self._preflight()

        selected: list[tuple[Suite, list[Case]]] = []
        results: list[CaseResult] = []
        for suite in suites:
            cases = [c for c in suite.cases if only is None or c.id in only]
            if not cases:
                continue
            absent = sorted(set(suite.requires) - caps)
            if absent:
                reason = f"missing capability: {', '.join(absent)}"
                results.extend(
                    CaseResult(id=c.id, suite=suite.name, status="skip", reason=reason) for c in cases
                )
                continue
            selected.append((suite, cases))

        original = await self._team_limits()
        needs_cache = any("cache" in s.requires for s, _ in selected)
        mapping = {"run_id": self.cfg.run_id}
        try:
            if selected:
                patch = {"rpm_cap": RAISED_CAP, "tpm_cap": RAISED_TPM}
                if needs_cache:
                    patch["semantic_cache_enabled"] = True
                await self._patch_team(patch)
                await self.mock.post("/_chaos/reset")
                for suite, cases in selected:
                    for case in cases:
                        results.append(await self._run_case(suite, case, {**mapping, "case_id": case.id}))
        finally:
            await self._restore(original)
        order = {c.id: i for i, (s, cs) in enumerate(selected) for c in cs}
        results.sort(key=lambda r: (r.status == "skip", order.get(r.id, 10**6)))
        return RunResult(
            run_id=self.cfg.run_id,
            capabilities=sorted(caps),
            results=results,
            duration_s=round(time.perf_counter() - started, 2),
        )

    async def _restore(self, original: dict) -> None:
        for attempt in (1, 2):
            try:
                await self._patch_team(
                    {
                        "rpm_cap": original["rpm_cap"],
                        "tpm_cap": original["tpm_cap"],
                        "semantic_cache_enabled": original["semantic_cache_enabled"],
                    }
                )
                await self.mock.post("/_chaos/reset")
                return
            except (RunnerError, httpx.HTTPError):
                if attempt == 2:
                    raise RunnerError(
                        f"FAILED TO RESTORE team {self.cfg.team_id!r} limits to {original}; fix them by hand"
                    ) from None


async def _sleep(seconds: float) -> None:
    import asyncio

    await asyncio.sleep(seconds)


__all__ = ["CaseResult", "RunConfig", "RunResult", "Runner", "RunnerError", "StepResult", "SuiteError"]
