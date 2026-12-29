# Issue #7772 — Pending values / decisions

| Item | Current default | Pending decision / needed measurement | Owner / next step |
|---|---|---|---|
| `SESSION_TOKEN_PREFLIGHT_RETRIES` (`RUNTIME_SESSION_TOKEN_PREFLIGHT_RETRIES`) | 2 | Measure task token sync/`/env` recovery latency distribution and the acceptable ACP startup delay budget; confirm or adjust retry count. | Observe session-token preflight warning/retry logs for one release cycle. |
| `SESSION_TOKEN_PREFLIGHT_BACKOFF_SECONDS` (`RUNTIME_SESSION_TOKEN_PREFLIGHT_BACKOFF_SECONDS`) | 0.5s | Measure transient recovery latency and startup delay budget to set backoff interval; keep total wait bounded. | Same observation and load evidence as retries. |
