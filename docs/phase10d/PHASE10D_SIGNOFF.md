# Phase 10 sign-off checklist (after 10d)

Code is complete. Phase 10 closes when these are green or consciously waived:

- [ ] `kind.yml` green on both matrix entries (1.34 and 1.37). Expect to tune thresholds on the first run; the report in the job summary has the measured numbers.
- [ ] `redis-sentinel-chaos` green (10b).
- [ ] `cache-real-redis` green (9b; also closes the 9b sign-off).
- [ ] `helm.yml` green, including the new `test_kind_smoke_assets.py` render test.
- [ ] `promtool check rules deploy/prometheus/slo.yml deploy/prometheus/alerts.yml`.
- [ ] Production values set: `image.repository`, NetworkPolicy namespaces/CIDRs, resource sizing.
- [ ] Mark `kind.yml` as a required check after two green runs on main.
