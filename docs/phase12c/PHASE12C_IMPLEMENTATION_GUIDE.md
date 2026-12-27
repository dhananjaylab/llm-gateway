# Phase 12c — streaming scoring and the advisory route report

Closes Phase 12 (scoping: `docs/phase12a/PHASE12_KICKOFF_SCOPING.md`, G9). Two independent additions; nothing in
routing, resilience, rate limiting or providers changes.

## 1. Streamed responses are scored (online eval)

Until now only non-streaming responses were scored. With `EVAL_ONLINE_ENABLED=true` and a team opted in
(`eval_enabled`), streams are now sampled too.

How it works
1. `QualityService.begin_stream()` decides **before the first chunk**: opt-in, judge-team exclusion, base/team
   sample rate, per-minute cap (`rate_cap` drop). No fallback boost (the serving model is not known yet).
   Unsampled streams buffer nothing.
2. A sampled stream is mirrored into a `StreamCapture` (`app/quality/streaming.py`): bounded by
   `EVAL_STREAM_CAPTURE_CHARS` (default 16000), `feed()` never raises, memory is released on overflow.
3. After the stream ends **cleanly**, `finish_stream()` queues it exactly like a non-streaming sample (PII redaction,
   content cap, same scorers/judge/results stream). Record reasons are `base,stream`.
4. Otherwise it is skipped and counted in `gen_ai_eval_stream_skipped_total{reason}`:
   `over_cap` (answer longer than the cap), `tools` (tool-call stream), `incomplete` (client left, upstream error,
   cancellation, no finish reason, no text).
5. Every hook in `_stream_response` is wrapped: scoring cannot delay, alter or fail the client stream. Client bytes
   are identical with and without capture (tested).

The skip counter is deliberately separate from `gen_ai_eval_dropped_total`, so `EvalDropRateHigh` is unaffected.
New Grafana panel 19 (Quality dashboard) shows skips by reason.

Config: `EVAL_STREAM_CAPTURE_CHARS` (new). Everything else reuses the 11b eval settings.

## 2. `evals.route_report` (read-only, advisory)

```
python -m evals.route_report --redis-url redis://host:6379/0 [--limit 5000] [--delta 0.05] [--json]
python -m evals.route_report --pairs-file pairs.jsonl [--json]
```
Groups shadow pairs (`shadow:pairs`, Phase 12a, or a JSONL export with the stream's field names) by
(route, candidate), reuses the paired comparison, and gives one advice class per row, ranked best first:

| advice | meaning |
|---|---|
| `canary_candidate` | no regression detected with enough pairs, and cost or latency ratio <= 0.9 with no offsetting penalty (cost >= 1.1x or latency >= 1.3x) |
| `no_clear_benefit` | no regression detected, nothing gained (or a penalty offsets it) |
| `insufficient_evidence` | < 30 pairs, or fewer than the pairs needed to see a `--delta` regression |
| `do_not_switch` | some scorer shows the candidate worse (paired CI above zero) |

It never says "switch". `canary_candidate` prints the `evals.canary_plan` command to size a canary (12b). It changes
nothing; promotion stays a human decision (G2). Exit 0 whenever a report is produced, 2 on usage/unreadable input.

## Limits to keep in mind
- Streams are **not canaried** and the shadow mirror is still non-streaming only.
- Skipped streams are not random (long and tool streams are excluded), so streamed scores describe short text-only
  answers; read the skip counter next to them.
- Whole-stream scoring after completion only; no time-to-first-token or mid-stream quality.
- Report is heuristic unless pairs carry judge scores (`judge_pairs`).

## Tests
`tests/unit/test_stream_scoring.py` (capture, sampling, skip reasons, e2e byte identity, failure isolation,
no content in Redis/metrics/logs, disconnect and upstream-error accounting), `tests/unit/test_route_report.py`
(classification edges, ordering, malformed input, CLI, Redis load).
