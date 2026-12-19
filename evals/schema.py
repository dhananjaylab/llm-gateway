"""Suite files: load, validate, template. A typo in a suite must fail at load time, not pass silently."""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

KNOWN_CAPABILITIES = frozenset({"request_recorder", "cache", "semantic_cache"})

# Every key an `expect:` block may use. Unknown keys are rejected: an unrecognised
# expectation that is silently ignored is a test that always passes.
EXPECT_KEYS = frozenset(
    {
        "status",
        "served_model",
        "served_provider",
        "cache",
        "error_type",
        "error_chain",
        "content_contains",
        "content_excludes",
        "content_regex",
        "json_valid",
        "max_latency_ms",
        "upstream_contains",
        "upstream_excludes",
    }
)
UPSTREAM_KEYS = frozenset({"upstream_contains", "upstream_excludes"})
_CASE_KEYS = frozenset(
    {"id", "description", "tags", "chaos", "steps", "model", "api_key", "request", "expect"}
)
_STEP_KEYS = frozenset({"model", "api_key", "request", "expect"})
_SUITE_KEYS = frozenset({"suite", "description", "order", "requires", "defaults", "cases"})
_DEFAULT_KEYS = frozenset({"model", "api_key", "request"})
_CHAOS_KEYS = frozenset({"provider", "model", "error_rate", "latency_ms", "status_code"})
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_TEMPLATE_RE = re.compile(r"\{\{\s*(\w+)\s*\}\}")


class SuiteError(ValueError):
    """A suite file is malformed. The message names the file and the case."""


@dataclass(frozen=True)
class Step:
    model: str | None
    api_key: str | None  # None = omit the header (an explicit "no key" request)
    api_key_set: bool  # False = inherit the suite default
    request: dict
    expect: dict


@dataclass(frozen=True)
class Case:
    id: str  # suite/case
    suite: str
    description: str
    tags: tuple[str, ...]
    chaos: tuple[dict, ...]
    steps: tuple[Step, ...]


@dataclass(frozen=True)
class Suite:
    name: str
    description: str
    order: int
    requires: tuple[str, ...]
    defaults: dict
    cases: tuple[Case, ...]
    path: str = field(default="", compare=False)


def substitute(obj, mapping: dict[str, str]):
    """Deep-copy `obj`, replacing {{name}} in every string (keys untouched). Unknown names raise."""

    def _sub(text: str) -> str:
        def repl(m: re.Match) -> str:
            name = m.group(1)
            if name not in mapping:
                raise SuiteError(f"unknown template variable {{{{{name}}}}}")
            return mapping[name]

        return _TEMPLATE_RE.sub(repl, text)

    if isinstance(obj, str):
        return _sub(obj)
    if isinstance(obj, list):
        return [substitute(x, mapping) for x in obj]
    if isinstance(obj, dict):
        return {k: substitute(v, mapping) for k, v in obj.items()}
    return copy.deepcopy(obj)


def _check_keys(where: str, got: dict, allowed: frozenset[str]) -> None:
    unknown = sorted(set(got) - allowed)
    if unknown:
        raise SuiteError(f"{where}: unknown key(s) {unknown}; allowed: {sorted(allowed)}")


def _parse_step(where: str, raw: dict) -> Step:
    _check_keys(where, raw, _STEP_KEYS)
    expect = raw.get("expect") or {}
    if not isinstance(expect, dict) or not expect:
        raise SuiteError(f"{where}: needs a non-empty `expect` mapping")
    _check_keys(f"{where}.expect", expect, EXPECT_KEYS)
    return Step(
        model=raw.get("model"),
        api_key=raw.get("api_key"),
        api_key_set="api_key" in raw,
        request=raw.get("request") or {},
        expect=expect,
    )


def _parse_suite(path: Path) -> Suite:
    raw = yaml.safe_load(path.read_text())
    if not isinstance(raw, dict):
        raise SuiteError(f"{path}: top level must be a mapping")
    _check_keys(str(path), raw, _SUITE_KEYS)
    name = raw.get("suite")
    if not isinstance(name, str) or not _ID_RE.match(name):
        raise SuiteError(f"{path}: `suite` must be a lowercase slug, got {name!r}")
    requires = tuple(raw.get("requires") or ())
    bad = sorted(set(requires) - KNOWN_CAPABILITIES)
    if bad:
        raise SuiteError(f"{path}: unknown capability {bad}; known: {sorted(KNOWN_CAPABILITIES)}")
    defaults = raw.get("defaults") or {}
    _check_keys(f"{path} defaults", defaults, _DEFAULT_KEYS)

    cases: list[Case] = []
    seen: set[str] = set()
    for idx, rc in enumerate(raw.get("cases") or []):
        _check_keys(f"{path} case #{idx}", rc, _CASE_KEYS)
        cid = rc.get("id")
        if not isinstance(cid, str) or not _ID_RE.match(cid):
            raise SuiteError(f"{path} case #{idx}: `id` must be a lowercase slug, got {cid!r}")
        where = f"{name}/{cid}"
        if cid in seen:
            raise SuiteError(f"{where}: duplicate case id in {path}")
        seen.add(cid)
        if "steps" in rc:
            if any(k in rc for k in ("model", "api_key", "request", "expect")):
                raise SuiteError(f"{where}: use either `steps` or the single-step shorthand, not both")
            raw_steps = rc["steps"]
        else:
            raw_steps = [{k: rc[k] for k in ("model", "api_key", "request", "expect") if k in rc}]
        if not raw_steps:
            raise SuiteError(f"{where}: no steps")
        steps = tuple(_parse_step(f"{where} step {i}", s) for i, s in enumerate(raw_steps))
        chaos = tuple(rc.get("chaos") or ())
        for rule in chaos:
            _check_keys(f"{where} chaos", rule, _CHAOS_KEYS)
            if "provider" not in rule:
                raise SuiteError(f"{where}: every chaos rule needs a `provider`")
        uses_upstream = any(set(s.expect) & UPSTREAM_KEYS for s in steps)
        if uses_upstream and "request_recorder" not in requires:
            raise SuiteError(
                f"{where}: uses upstream_* checks, so the suite must list `request_recorder` in `requires`"
            )
        cases.append(
            Case(
                id=where,
                suite=name,
                description=rc.get("description", ""),
                tags=tuple(rc.get("tags") or ()),
                chaos=chaos,
                steps=steps,
            )
        )
    if not cases:
        raise SuiteError(f"{path}: no cases")
    return Suite(
        name=name,
        description=raw.get("description", ""),
        order=int(raw.get("order", 50)),
        requires=requires,
        defaults=defaults,
        cases=tuple(cases),
        path=str(path),
    )


def load_suites(directory: str | Path) -> list[Suite]:
    """All *.yaml suites in `directory`, ordered by (order, name). Case ids are unique across suites."""
    paths = sorted(Path(directory).glob("*.yaml"))
    if not paths:
        raise SuiteError(f"no suite files (*.yaml) in {directory}")
    suites = [_parse_suite(p) for p in paths]
    names = [s.name for s in suites]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise SuiteError(f"duplicate suite name(s): {dupes}")
    return sorted(suites, key=lambda s: (s.order, s.name))
