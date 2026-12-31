# Issue #8018 — Engine probe retry and cleanup numeric basis (B2)

This split-out PR changes the worker's engine-probe retry and cleanup
behaviour. It adds no new numeric defaults: it reuses constants and helpers
that are already registered in the repository.

Requirement record (2026-12-30): automatic engine probing must perform at
most three total attempts for transient inconclusive/timeout failures, must
confirm cleanup before another attempt, and manual probe-job cleanup must
have a bounded wait/timeout. The pre-existing resource-busy (130597) policy
is preserved as a separate four-attempt budget; when classes alternate the
combined total is capped at max(3, 4) = 4 attempts.

| Item | Default / cap | Env override | Source |
|---|---|---|---|
| Auto-probe transient total attempts | 3 total (2 retries) for inconclusive/timeout transient failures, hard cap 3 (resource-busy 130597 uses the separate budget below) | `CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS` (existing helper) | Requirement record above + registered sandbox-probe helper `_sandbox_probe_attempts`; see `docs/issue-8538/numeric-basis.md` |
| Auto-probe retry delay | 0.5s base, repeated for each allowed retry | `CLOUD_WORKER_SANDBOX_PROBE_BACKOFF_MS` (existing helper) | Existing registered sandbox-probe backoff policy; see `docs/issue-8538/numeric-basis.md` |
| Resource-busy (130597) retry budget | 4 total attempts (3 retries), waits 3s/8s/15s | `PROBE_RESOURCE_RETRIES` (restored existing variable, default 3; invalid/negative falls back to 3; values above 3 are clamped to 3) | Pre-existing worker resource-busy retry policy, preserved for compatibility |
| Probe-job cleanup kill attempts | 3 attempts in `wait_probe_cleanup` (+1 context-exit `kill(on_exit=True)`, at most 4 total) | inherited from `CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS` | Existing registered sandbox-probe attempts policy; bounded cleanup requirement |
| Probe-job cleanup timeout | 30s | inherited from existing `_PROBE_VERSION_TIMEOUT` | Existing constant `src/domains/runtime/agents/sandbox/backends/cloud_base.py` |
| Probe-job cleanup poll interval | 0.5s base | inherited from `CLOUD_WORKER_SANDBOX_PROBE_BACKOFF_MS` | Existing registered sandbox-probe backoff policy |
| Manual probe-job retry budget | unchanged (server max_attempts=5) | unchanged | Existing worker-job contract; cleanup failure is reported as non-retryable |

Engine-probe-specific recovery and cleanup-delay distributions are not yet
measured; they are tracked in `docs/issue-8018/pending-values.md`. No new
unregistered default was introduced by this change.

Production wiring calls `_probe_transient_backoffs()`: it uses the registered
`_sandbox_probe_backoff_ms()` value (500ms by default) for each allowed retry
(0.5s, 0.5s at the 3-attempt cap), not 5s/10s. Resource-busy (`130597`)
creation/probe failures keep the pre-existing dedicated retry loop:
`PROBE_RESOURCE_RETRIES` defaults to 3 (4 total attempts) with 3s/8s/15s waits;
values above 3 are clamped to 3 so the env override cannot exceed the 4-attempt
combined cap.
Creation failures that happen before the sandbox exists skip cleanup and are
retried when they are transport/5xx/408/429-class errors; non-retryable creation
errors fail immediately with the original exception preserved. Partial engine
results are accepted only after the transient retry budget is exhausted (or on
manual probe), marked `inconclusive`, and are not written to the probe cache.
When transient and resource-busy failures alternate, each class keeps its own
counter but total attempts are capped at max(3, 4) = 4 to keep the probe
budget bounded.
