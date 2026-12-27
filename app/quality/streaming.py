"""
Streaming capture for online scoring (Phase 12c, docs/phase12a/PHASE12_KICKOFF_SCOPING.md G9).

Closes the biggest blind spot left by 11b: streamed responses were never scored. The rule is the same as for
everything on the request path -- the client's stream is never delayed, altered or failed by scoring:

  * the sampling decision is made BEFORE the first chunk (`QualityService.begin_stream`), so an
  unsampled stream
    costs one dict lookup and nothing is buffered for it;
  * a sampled stream is mirrored into a buffer capped at EVAL_STREAM_CAPTURE_CHARS; `feed()` is a
  bounded string
    append, never raises, and stops appending once the cap is passed;
  * scoring happens only after the stream ends CLEANLY (a finish reason was seen, the client did not
  disconnect,
    the upstream did not error). Otherwise the capture is skipped and counted -- a cut-off stream says nothing
    about the model;
  * an over-cap answer, or one carrying tool-call fragments, is skipped and counted instead of being scored
    truncated or half-understood.

What this does NOT do: score a stream while it is running, or measure time-to-first-token/inter-chunk quality.
Skipped streams are not random (long answers and tool streams are over-represented among them), so streamed
scores describe short, text-only streamed answers; the skip counter says how much was excluded.
"""

from __future__ import annotations

from dataclasses import dataclass, field

SKIP_OVER_CAP = "over_cap"
SKIP_INCOMPLETE = "incomplete"
SKIP_TOOLS = "tools"


@dataclass
class StreamCapture:
    limit: int
    reasons: tuple[str, ...] = ()
    _parts: list[str] = field(default_factory=list)
    _size: int = 0
    overflow: bool = False
    tools: bool = False
    finish_reason: str | None = None
    response_id: str | None = None
    provider: str | None = None
    model_served: str | None = None
    disconnected: bool = False

    def feed(self, chunk) -> None:
        """Mirror one chunk. Synchronous, bounded, never raises (it must not be able to break the stream)."""
        try:
            self.response_id = self.response_id or chunk.id
            self.provider = chunk.provider
            self.model_served = chunk.model_served
            if chunk.finish_reason:
                self.finish_reason = chunk.finish_reason
            if chunk.tool_call_deltas:
                self.tools = True
            delta = chunk.delta
            if delta and not self.overflow:
                self._size += len(delta)
                if self._size > self.limit:
                    self.overflow = True
                    self._parts.clear()  # release the memory as soon as the answer is known to be over cap
                else:
                    self._parts.append(delta)
        except Exception:
            self.overflow = True  # unknown state: do not score from it

    @property
    def text(self) -> str:
        return "".join(self._parts)

    def skip_reason(self) -> str | None:
        """None = score it."""
        if self.disconnected or not self.finish_reason or self.response_id is None:
            return SKIP_INCOMPLETE
        if self.tools:
            return SKIP_TOOLS
        if self.overflow:
            return SKIP_OVER_CAP
        if not self._parts:
            return SKIP_INCOMPLETE  # nothing but a finish frame: no text to score
        return None
