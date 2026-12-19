"""
Phase 11a: offline eval harness for the gateway.

Runs declarative cases (evals/suites/*.yaml) against a LIVE gateway plus the
repo's mock providers, asserts on what the gateway does (which model served a
request, whether the cache hit, what was sent upstream), and gates CI on
regressions against a committed baseline (evals/baseline.json).

It measures gateway behaviour, not model quality: the mock providers return
fixed text. Scoring real model output is Phase 11b (online) and is a separate
mechanism on purpose.
"""
