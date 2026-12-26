# Numeric Values and Pending Evidence (Observability and Engine Exit)

Provisional defaults introduced by the observability log-signature patrol, alert policy,
serial-PR guards, error-log grouping and engine-exit evidence features. None is claimed as
measured or sourced; each row records the measurement still needed before the value is treated
as final. Changing any value requires updating this ledger and the adjacent source comment in
the same commit.

| Variable | Current default | Location | Measurement needed | Status |
|---|---:|---|---|---|
| `MAX_SIGNATURE_LEN` | 191 | `src/domains/insight/observability/log_signatures.py` | Distribution of long `obs_log` messages and index column width limits | INSUFFICIENT DATA TO VERIFY |
| `SPIKE_MULTIPLIER` | 3.0 | `src/domains/insight/observability/log_signatures.py` | Per-window family count distribution and spike false-positive/false-negative rate | INSUFFICIENT DATA TO VERIFY |
| `BASELINE_WINDOW` | 12 | `src/domains/insight/observability/log_signatures.py` | Patrol window baseline and incident recurrence period measurements | INSUFFICIENT DATA TO VERIFY |
| `MIN_BASELINE_WINDOWS` | 1 | `src/domains/insight/observability/log_signatures.py` | First-window noise distribution and minimum mature-window count | INSUFFICIENT DATA TO VERIFY |
| `SERIAL_PR_AGE_WARNING_HOURS` / `SERIAL_PR_AGE_SEVERE_HOURS` / `SERIAL_PR_AGE_CRITICAL_HOURS` | 24.0 / 72.0 / 168.0 | `src/domains/insight/observability/alerts.py` | Production serial-PR blocking duration distribution and acceptable escalation latency | INSUFFICIENT DATA TO VERIFY |
| `_SHORT_CACHE_TTL` | 10.0 | `src/domains/insight/observability/alerts.py` | Alert evaluation latency under concurrency and rule-change propagation delay | INSUFFICIENT DATA TO VERIFY |
| `_SHORT_CACHE_MAX` | 512 | `src/domains/insight/observability/alerts.py` | Per-instance visible repo/rule count distribution and memory budget | INSUFFICIENT DATA TO VERIFY |
| `EVENT_RETENTION_DAYS` | 90 | `src/domains/insight/observability/alerts.py` | Alert event production growth and compliance retention requirement | INSUFFICIENT DATA TO VERIFY |
| `RETENTION_DAYS` | 14 | `src/domains/insight/observability/plugin_audit.py` | Plugin call audit production growth and query retention requirement | INSUFFICIENT DATA TO VERIFY |
| `_ERRLOG_COLLECT_FACTOR` / `_ERRLOG_COLLECT_MAX` / `_ERRLOG_MAX_GROUPS` | 8 / 5000 / 200 | `src/domains/insight/routes/dashboard.py` | Error-log window volume, collection cap and group cap memory/response budget | INSUFFICIENT DATA TO VERIFY |
| `_CLEANUP_RETENTION_DAYS` | 7 | `src/domains/insight/routes/latency.py` | `api_latency_log` growth and query performance retention measurement | INSUFFICIENT DATA TO VERIFY |
| `MAX_CONCURRENT_CAP` | 20 | `src/domains/runtime/engine/concurrency.py` | Per-worker memory pressure at candidate concurrency caps | INSUFFICIENT DATA TO VERIFY |
| `BYTES_PER_SLOT` | 1.5 GiB | `src/domains/runtime/engine/concurrency.py` | Measured per-task engine memory footprint and headroom under concurrent tasks | INSUFFICIENT DATA TO VERIFY |
| `STDOUT_TAIL_LINES` / `STDOUT_TAIL_MAX_BYTES` | 200 / 64 KiB | `src/domains/runtime/engine/engine_exit_evidence.py` | Engine crash stdout tail lines/bytes needed for root-cause reproduction | INSUFFICIENT DATA TO VERIFY |
| `_ENGINE_EXIT_STREAK_ALERT_DEFAULT` | 2 | `src/domains/runtime/engine/engine_exit_evidence.py` | Same-repo consecutive empty-stderr crash escalation threshold measurement | INSUFFICIENT DATA TO VERIFY |
| `_ENGINE_STARTUP_CHECK_TIMEOUT_DEFAULT` | 5.0 | `src/domains/runtime/engine/engine_exit_evidence.py` | Distribution of engine `--version` startup probe durations | INSUFFICIENT DATA TO VERIFY |
| `_ENGINE_STARTUP_RETRY_TTL_DEFAULT` | 60.0 | `src/domains/runtime/engine/engine_exit_evidence.py` | Startup probe retry hit rate over task lifetime | INSUFFICIENT DATA TO VERIFY |
| `_ARTIFACTS_MAX_FILES_DEFAULT` / `_ARTIFACTS_MAX_AGE_HOURS_DEFAULT` | 500 / 72 | `src/domains/runtime/engine/engine_exit_evidence.py` | Engine-exit artifact disk budget and retention window measurement | INSUFFICIENT DATA TO VERIFY |