# Issue #7772 — Numeric basis (B2)

The session-token preflight retry budget bounds how long an ACP session waits
for a transiently unavailable task token before failing fast.

| Constant | Default | Env override | Source | Basis |
|---|---|---|---|---|
| `SESSION_TOKEN_PREFLIGHT_RETRIES` | 2 | `RUNTIME_SESSION_TOKEN_PREFLIGHT_RETRIES` | Explicit requirement (Issue #7772 spec) + provisional, pending measurement | Spec requires token missing/invalid to be detected at startup preflight with bounded retry instead of a long 401 wait. Provisional 2 refresh attempts bound extra wait while allowing a transient `/env` read to recover. Final value awaits recovery-latency measurement. |
| `SESSION_TOKEN_PREFLIGHT_BACKOFF_SECONDS` | 0.5s | `RUNTIME_SESSION_TOKEN_PREFLIGHT_BACKOFF_SECONDS` | Explicit requirement (Issue #7772 spec) + provisional, pending measurement | Paired with retries=2, total backoff is 1.0s, keeping the startup preflight budget inside the fail-fast intent. Final value awaits measurement of token sync recovery latency and the acceptable ACP startup delay budget. |

## Verification
- Both values are resolved at module import through env overrides with
  invalid/out-of-range values falling back to the defaults.
- `tests/runtime/test_issue_7772_session_token_preflight.py` covers retry
  counts on worker and direct paths.
- Pending measurement is tracked in `docs/issue-7772/pending-values.md`.
