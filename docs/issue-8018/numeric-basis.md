# Issue #8018 — Engine probe retry and cleanup numeric basis (B2)

This split-out PR changes the worker's engine-probe retry and cleanup
behaviour. It adds no new numeric defaults: it reuses constants and helpers
that are already registered in the repository.

Requirement record (2026-12-30): automatic engine probing must perform at
most three total attempts, must confirm cleanup before another attempt, and
manual probe-job cleanup must have a bounded wait/timeout.

| Item | Default / cap | Env override | Source |
|---|---|---|---|
| Auto-probe total attempts | 3 total (2 retries), hard cap 3 | `CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS` (existing helper) | Requirement record above + registered sandbox-probe helper `_sandbox_probe_attempts`; see `docs/issue-8538/numeric-basis.md` |
| Auto-probe retry delay | 0.5s base, repeated for each allowed retry | `CLOUD_WORKER_SANDBOX_PROBE_BACKOFF_MS` (existing helper) | Existing registered sandbox-probe backoff policy; see `docs/issue-8538/numeric-basis.md` |
| Probe-job cleanup kill attempts | 3 total | inherited from `CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS` | Existing registered sandbox-probe attempts policy; bounded cleanup requirement |
| Probe-job cleanup timeout | 30s | inherited from existing `_PROBE_VERSION_TIMEOUT` | Existing constant `src/domains/runtime/agents/sandbox/backends/cloud_base.py` |
| Probe-job cleanup poll interval | 0.5s base | inherited from `CLOUD_WORKER_SANDBOX_PROBE_BACKOFF_MS` | Existing registered sandbox-probe backoff policy |
| Manual probe-job retry budget | unchanged (server max_attempts=5) | unchanged | Existing worker-job contract; cleanup failure is reported as non-retryable |

Engine-probe-specific recovery and cleanup-delay distributions are not yet
measured; they are tracked in `docs/issue-8018/pending-values.md`. No new
unregistered default was introduced by this change.

Production wiring calls `_probe_transient_backoffs()`: it uses the registered
`_sandbox_probe_backoff_ms()` value (500ms by default) for each allowed retry
(0.5s, 0.5s at the 3-attempt cap), not 5s/10s. The former 130597-only
resource-busy loop (4 attempts with 3s/8s/15s waits) is replaced by this
registered 3-attempt, 500ms budget; tests cover the production backoff helper
and the env override.
