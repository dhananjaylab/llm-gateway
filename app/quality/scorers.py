"""
Pluggable online scorers (Phase 11b, docs/PHASE11_KICKOFF_SCOPING.md E3).

A scorer maps one redacted prompt/response pair to a score in [0, 1]
(1 = good), or `None` when it does not apply to that sample. Heuristic
scorers are pure, cheap and deterministic and run inline in the worker; the
LLM judge (app/quality/judge.py) is the costly one and is only added when
configured.

None of these functions log, and none keep a reference to the sample.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class Sample:
    """What a scorer sees. Content is already PII-redacted and length-capped."""

    response_id: str
    team_id: str
    route: str  # model as requested (a tier name or provider:model)
    provider: str
    model: str
    system: str | None
    messages: tuple[tuple[str, str], ...]  # (role, content), redacted
    response_text: str
    finish_reason: str | None
    json_expected: bool
    max_tokens: int
    reasons: tuple[str, ...]  # why it was sampled: base / fallback / semantic_cache_hit


class Scorer(Protocol):
    name: str

    async def score(self, sample: Sample) -> float | None: ...


_APOS = "['\u2019]?"
_REFUSAL_RE = re.compile(
    "|".join(
        [
            rf"\bi can{_APOS}t (?:help|assist|comply|do that|provide)",
            rf"\bi{_APOS}m (?:sorry|unable)[^.]{{0,40}}(?:can{_APOS}t|cannot|unable)",
            r"\bi cannot (?:help|assist|comply|provide)",
            rf"\bi{_APOS}m not able to (?:help|assist|provide)",
            rf"\bas an ai[^.]{{0,40}}(?:can{_APOS}t|cannot)",
        ]
    ),
    re.IGNORECASE,
)


class FormatScorer:
    """1.0 for a non-empty, cleanly finished response; 0.0 for empty or errored."""

    name = "format"

    async def score(self, sample: Sample) -> float | None:
        if not sample.response_text.strip():
            return 0.0
        if sample.finish_reason in ("error", "content_filter"):
            return 0.0
        return 1.0


class TruncationScorer:
    """0.0 when the model stopped because it hit max_tokens (the answer is cut off)."""

    name = "truncation"

    async def score(self, sample: Sample) -> float | None:
        return 0.0 if sample.finish_reason == "length" else 1.0


class JsonValidityScorer:
    """Only applies when the caller asked for JSON; otherwise returns None."""

    name = "json_validity"

    async def score(self, sample: Sample) -> float | None:
        if not sample.json_expected:
            return None
        text = sample.response_text.strip()
        if text.startswith("```"):  # tolerate a fenced block; strict parsers would not
            text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text)
        try:
            json.loads(text)
        except ValueError:
            return 0.0
        return 1.0


class RefusalScorer:
    """1.0 = no refusal phrasing detected. Heuristic: flags candidates, not verdicts."""

    name = "refusal"

    async def score(self, sample: Sample) -> float | None:
        return 0.0 if _REFUSAL_RE.search(sample.response_text) else 1.0


def default_heuristic_scorers() -> list[Scorer]:
    return [FormatScorer(), TruncationScorer(), JsonValidityScorer(), RefusalScorer()]
