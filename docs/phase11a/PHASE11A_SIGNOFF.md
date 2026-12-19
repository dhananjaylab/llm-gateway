# Phase 11a — Sign-off checklist

Verified by me (sandbox, no Docker):
- [x] Full suite 684 passed / 35 skipped ×3 (605/35 baseline + 79 new), zero flakes
- [x] `ruff check` and `ruff format --check` clean; protected surfaces untouched
- [x] 9/9 mutations of harness logic caught by the tests
- [x] Live run vs a real gateway process (Redis 7 + local mock): 19 pass, 4 skipped, exit 0, repeatable; team caps/flag restored
- [x] Reordering a tier's fallback chain produced 3 regressions and exit 1 (earlier run)

Needs you:
- [ ] `evals.yml` green on GitHub Actions (compose override + `--wait` never ran under real Docker here)
- [ ] Regenerate `evals/baseline.json` from the CI run if it differs (upload-artifact holds `evals-report.json`)
- [ ] Decide whether to mark `evals` a required check after two green runs
- [ ] Inputs for 11b: opt-in teams, judge model + budget, consent for redacted in-memory content
