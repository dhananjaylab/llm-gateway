# Phase 12a sign-off

## Verified (sandbox)
- Suite on main 444aa06 + this delivery: 952 passed / 37 skipped, three runs, zero flakiness; ruff check/format clean;
  `evals validate` ok (5 suites, 23 cases).
- Protected surfaces (`app/resilience`, `app/ratelimit`, `app/providers`, `app/core/pricing.py`) byte-identical.
- Mutation check (baseline green first): 19 of 20 mutants caught. The survivor (`body["stream"] = False` removed) is
  equivalent: streaming requests are already refused before the body is built; the line is kept as defence in depth.
  An earlier round found 4 survivors (scorer-set intersection, redaction of both arms, drop alert counting
  `rate_cap`); tests were added for each.

## NOT verified
- Real candidate quality, real judge agreement (no labels), real provider behaviour: fake adapters only.
- The two new alerts under `promtool` (not available here): CI job `prometheus-rules` is their first real run.
- Dashboard panels in Grafana; Redis Sentinel/cluster behaviour of `routing:shadow` and `shadow:pairs`.
- SonarCloud (still failing on new-code rating; findings not visible to me; please paste them).

## Needs your decision
1. Candidate model pair, the tier it replaces, and the `system-shadow` budget (no default is shipped).
2. May production prompts go to the candidate's provider? (allow-list is the control.)
3. Recipient for `CanaryRolledBack` (12b).
