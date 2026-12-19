"""
Request recorder for the mock-providers test double (Phase 11a).

The mock's responses are fixed text, so a test cannot see WHAT the gateway
sent upstream: whether the team's system-prompt prefix was injected, or whether
an email address was redacted before it left the gateway. This keeps the last
few request bodies in memory and serves them on `GET /_requests`, so the eval
harness (evals/) can assert on the outbound request, which is where those two
behaviours actually live.

Same lifetime rules as chaos.py: in-memory, per process, never persisted, gone
on restart. A bounded deque, so an eval run cannot grow the mock without limit.
"""

from __future__ import annotations

import itertools
import time
from collections import deque
from threading import Lock


class RequestRecorder:
    def __init__(self, maxlen: int = 200) -> None:
        self._entries: deque[dict] = deque(maxlen=maxlen)
        self._seq = itertools.count(1)
        self._lock = Lock()

    def record(self, *, provider: str, model: str, payload: object) -> int:
        with self._lock:
            seq = next(self._seq)
            self._entries.append(
                {"seq": seq, "ts": time.time(), "provider": provider, "model": model, "payload": payload}
            )
            return seq

    def snapshot(self, *, provider: str | None = None, since_seq: int = 0, limit: int = 200) -> dict:
        """Entries with seq > since_seq (oldest first), plus the newest seq ever issued."""
        with self._lock:
            entries = [
                e
                for e in self._entries
                if e["seq"] > since_seq and (provider is None or e["provider"] == provider)
            ]
            latest = self._entries[-1]["seq"] if self._entries else since_seq
        return {"latest_seq": latest, "requests": entries[-limit:]}

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
