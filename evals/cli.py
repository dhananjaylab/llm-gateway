"""
python -m evals validate            load and check the suites; no network
python -m evals list                one line per case
python -m evals run [options]       run against a live gateway

Exit codes: 0 gate passed, 1 gate failed (regression, new failing case, dropped case,
or any failure when there is no baseline), 2 usage / configuration / connectivity error.
"""

from __future__ import annotations

import argparse
import asyncio
import fnmatch
import json
import os
import sys
from pathlib import Path

import httpx

from evals import report
from evals.runner import RunConfig, Runner, RunnerError
from evals.schema import KNOWN_CAPABILITIES, SuiteError, load_suites

_HERE = Path(__file__).resolve().parent


def _caps(value: str) -> frozenset[str]:
    caps = frozenset(c for c in value.split(",") if c)
    unknown = caps - KNOWN_CAPABILITIES
    if unknown:
        raise argparse.ArgumentTypeError(
            f"unknown capability {sorted(unknown)}; known: {sorted(KNOWN_CAPABILITIES)}"
        )
    return caps


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m evals", description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("validate", "list", "run"):
        sp = sub.add_parser(name)
        sp.add_argument("--suites", default=str(_HERE / "suites"))
        if name == "run":
            sp.add_argument("--base-url", default=os.environ.get("GATEWAY_BASE_URL", "http://localhost:8000"))
            sp.add_argument(
                "--mock-url", default=os.environ.get("MOCK_PROVIDERS_BASE_URL", "http://localhost:9000")
            )
            sp.add_argument("--admin-key", default=os.environ.get("GATEWAY_ADMIN_KEY", ""))
            sp.add_argument("--team", default="data-science")
            sp.add_argument(
                "--has",
                type=_caps,
                default=frozenset(),
                help="capabilities the target provides: cache, semantic_cache",
            )
            sp.add_argument(
                "--require",
                type=_caps,
                default=frozenset(),
                help="capabilities that MUST be available, else exit 2",
            )
            sp.add_argument("--only", default="", help="glob over case ids, e.g. 'fallback/*'")
            sp.add_argument("--baseline", default=str(_HERE / "baseline.json"))
            sp.add_argument("--update-baseline", action="store_true")
            sp.add_argument(
                "--accept-failures",
                action="store_true",
                help="allow --update-baseline to record failing cases",
            )
            sp.add_argument("--wait-circuits", type=float, default=60.0)
            sp.add_argument("--report-json", default="")
            sp.add_argument("--summary-md", default="")
    return p


def _select(suites, pattern: str) -> set[str] | None:
    if not pattern:
        return None
    ids = {c.id for s in suites for c in s.cases}
    chosen = {i for i in ids if fnmatch.fnmatch(i, pattern)}
    if not chosen:
        raise SuiteError(f"--only {pattern!r} matches no case")
    return chosen


async def _run(args, suites, gateway: httpx.AsyncClient | None, mock: httpx.AsyncClient | None):
    cfg = RunConfig(
        team_id=args.team,
        admin_key=args.admin_key,
        declared_capabilities=args.has,
        required_capabilities=args.require,
        wait_circuits_seconds=args.wait_circuits,
    )
    own_gw = gateway is None
    gw = gateway or httpx.AsyncClient(base_url=args.base_url, timeout=30.0)
    mk = mock or httpx.AsyncClient(base_url=args.mock_url, timeout=10.0)
    try:
        return await Runner(cfg, gw, mk).run(suites, only=_select(suites, args.only))
    finally:
        if own_gw:
            await gw.aclose()
            await mk.aclose()


def main(
    argv: list[str] | None = None,
    *,
    gateway: httpx.AsyncClient | None = None,
    mock: httpx.AsyncClient | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    try:
        suites = load_suites(args.suites)
    except SuiteError as exc:
        print(f"suite error: {exc}", file=sys.stderr)
        return 2
    if args.command == "validate":
        n = sum(len(s.cases) for s in suites)
        print(f"ok: {len(suites)} suites, {n} cases")
        return 0
    if args.command == "list":
        for s in suites:
            req = f" (requires {', '.join(s.requires)})" if s.requires else ""
            print(f"{s.name}{req}")
            for c in s.cases:
                print(f"  {c.id}  [{len(c.steps)} step(s){', chaos' if c.chaos else ''}]  {c.description}")
        return 0

    try:
        result = asyncio.run(_run(args, suites, gateway, mock))
    except (RunnerError, SuiteError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    baseline_path = Path(args.baseline)
    try:
        baseline = report.load_baseline(baseline_path)
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"baseline error: {exc}", file=sys.stderr)
        return 2
    # A partial run (--only) is judged against the cases it selected: the rest were
    # not attempted, so they are not "dropped".
    selected = {r.id for r in result.results}
    scoped = {k: v for k, v in baseline.items() if k in selected} if args.only else baseline
    verdict = report.compare(result, scoped) if baseline else None
    summary = report.render_markdown(result, verdict)
    print(summary)
    if args.summary_md:
        with Path(args.summary_md).open("a") as fh:
            fh.write(summary)
    if args.report_json:
        Path(args.report_json).write_text(json.dumps(report.result_to_json(result), indent=2))

    failed = [r for r in result.results if r.status == "fail"]
    if args.update_baseline:
        if failed and not args.accept_failures:
            print(
                "refusing to record a baseline with failing cases (use --accept-failures to record them)",
                file=sys.stderr,
            )
            return 1
        updated_baseline = report.build_baseline(result)
        # Keep recorded cases this run did not touch (a --only update), but only while
        # they still exist: a deleted or renamed case must not linger and read as
        # "dropped" forever.
        known = {c.id for s in suites for c in s.cases}
        kept = {k: v for k, v in baseline.items() if k in known}
        updated_baseline["cases"] = {**kept, **updated_baseline["cases"]}
        baseline_path.write_text(json.dumps(updated_baseline, indent=2) + "\n")
        print(f"baseline written: {baseline_path}")
        return 0
    if verdict is None:
        print("no baseline: every case must pass (create one with --update-baseline)", file=sys.stderr)
        return 1 if failed else 0
    return 0 if verdict.gate_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
