# Issue #8018 — Pending probe-retry and cleanup measurements

The engine-probe path reuses the registered sandbox-probe retry and backoff
values (see `docs/issue-8018/numeric-basis.md`). The following engine-probe
specific measurements remain pending and must not be replaced by guessed
final values.

| Item | Current behaviour | Status | Measurement needed |
|---|---|---|---|
| Engine-probe retry backoff | Reuses registered 0.5s sandbox-probe base, repeated per allowed retry | `<undecided: engine-probe transient failure recovery distribution>` | CubeProxy/ACP transient recovery latency and retry-success rate for engine probing |
| Cleanup wait / poll cadence | Reuses registered sandbox-probe backoff base and existing version-probe timeout | `<undecided: engine-probe sandbox cleanup latency distribution>` | Time from kill request to confirmed sandbox removal, and cleanup-failure timeout rate |
| Cleanup failure rate | Bounded at three `wait_probe_cleanup` kill attempts (+ one context-exit kill, max 4 total) and a 30s overall timeout | `<undecided: production cleanup-failure rate>` | Distribution of kill failures and residual sandbox leaks |
