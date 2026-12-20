"""Baseline comparison (the CI gate) and report rendering."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from evals.runner import CaseResult, RunResult

BASELINE_VERSION = 1


@dataclass
class Verdict:
    regressions: list[str] = field(default_factory=list)  # passed in baseline, fails now
    new_failures: list[str] = field(default_factory=list)  # not in baseline and failing
    dropped: list[str] = field(
        default_factory=list
    )  # in baseline, not run and not skipped (deleted or renamed)
    improved: list[str] = field(default_factory=list)  # failed in baseline, passes now
    new_passing: list[str] = field(default_factory=list)  # not in baseline, passing

    @property
    def gate_ok(self) -> bool:
        return not (self.regressions or self.new_failures or self.dropped)

    @property
    def baseline_stale(self) -> bool:
        return bool(self.improved or self.new_passing)


def load_baseline(path: str | Path) -> dict[str, str]:
    p = Path(path)
    if not p.exists():
        return {}
    data = json.loads(p.read_text())
    if not isinstance(data, dict):
        raise ValueError(f"{p}: baseline must be a JSON object")
    if data.get("version") != BASELINE_VERSION:
        raise ValueError(f"{p}: unsupported baseline version {data.get('version')!r}")
    cases = data.get("cases")
    if not isinstance(cases, dict):
        raise ValueError(f"{p}: baseline 'cases' must be a JSON object")
    if any(
        not isinstance(case_id, str) or status not in {"pass", "fail"} for case_id, status in cases.items()
    ):
        raise ValueError(f"{p}: invalid baseline case entry")
    return dict(cases)


def build_baseline(result: RunResult) -> dict:
    return {
        "version": BASELINE_VERSION,
        "cases": {r.id: r.status for r in sorted(result.results, key=lambda r: r.id) if r.status != "skip"},
    }


def compare(result: RunResult, baseline: dict[str, str]) -> Verdict:
    """Skipped cases are neither compared nor 'dropped': a capability that is off is not a regression."""
    v = Verdict()
    ran = {r.id: r.status for r in result.results if r.status != "skip"}
    skipped = {r.id for r in result.results if r.status == "skip"}
    for cid, status in sorted(ran.items()):
        was = baseline.get(cid)
        if was is None:
            (v.new_passing if status == "pass" else v.new_failures).append(cid)
        elif was == "pass" and status == "fail":
            v.regressions.append(cid)
        elif was == "fail" and status == "pass":
            v.improved.append(cid)
    v.dropped = sorted(c for c in baseline if c not in ran and c not in skipped)
    return v


def _failure_lines(r: CaseResult) -> list[str]:
    lines = [f"- `{r.id}`: {r.reason}"] if r.reason else [f"- `{r.id}`"]
    for s in r.steps:
        for f in s.failures:
            lines.append(f"  - step {s.index}: {f.message}  (observed {s.summary})")
    return lines


def render_markdown(result: RunResult, verdict: Verdict | None) -> str:
    by_suite: dict[str, dict[str, int]] = {}
    for r in result.results:
        by_suite.setdefault(r.suite, {"pass": 0, "fail": 0, "skip": 0})[r.status] += 1
    out = [f"### Gateway evals (run {result.run_id}, {result.duration_s}s)", ""]
    out += ["| Suite | Pass | Fail | Skip |", "| --- | ---: | ---: | ---: |"]
    for suite, c in by_suite.items():
        out.append(f"| {suite} | {c['pass']} | {c['fail']} | {c['skip']} |")
    failed = [r for r in result.results if r.status == "fail"]
    if failed:
        out += ["", "**Failures**"]
        for r in failed:
            out += _failure_lines(r)
    skipped = sorted({(r.suite, r.reason) for r in result.results if r.status == "skip"})
    if skipped:
        out += ["", "**Skipped suites**"] + [f"- {s}: {why}" for s, why in skipped]
    if verdict is not None:
        out += ["", f"**Gate: {'PASS' if verdict.gate_ok else 'FAIL'}**"]
        for label, items in (
            ("Regressions (passed in baseline)", verdict.regressions),
            ("New cases failing", verdict.new_failures),
            ("In baseline but not run (deleted or renamed?)", verdict.dropped),
            ("Improved (update the baseline)", verdict.improved),
            ("New passing cases (update the baseline)", verdict.new_passing),
        ):
            if items:
                out.append(f"- {label}: {', '.join(f'`{i}`' for i in items)}")
    return "\n".join(out) + "\n"


def result_to_json(result: RunResult) -> dict:
    return {
        "run_id": result.run_id,
        "capabilities": result.capabilities,
        "duration_s": result.duration_s,
        "cases": [
            {
                "id": r.id,
                "status": r.status,
                "reason": r.reason,
                "duration_ms": r.duration_ms,
                "steps": [
                    {
                        "index": s.index,
                        "passed": s.passed,
                        "summary": s.summary,
                        "failures": [{"key": f.key, "message": f.message} for f in s.failures],
                    }
                    for s in r.steps
                ],
            }
            for r in result.results
        ],
    }
