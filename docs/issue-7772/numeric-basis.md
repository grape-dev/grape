# Issue #7772 — Numeric basis (B2)

The session-token preflight retry budget bounds how long an ACP session waits
for a transiently unavailable task token before failing fast.

PR #5257 round-2 architecture guard (B2 Critical): an `<undecided>` value must
not run as a final numeric default. Therefore the code no longer ships numeric
defaults; unset/invalid env disables the unverified refresh-retry behaviour
(fail-closed: single preflight, no refresh retry, no sleep). Pending measurement:
`docs/issue-7772/pending-values.md`.

| Constant | Default | Env override | Source | Basis |
|---|---|---|---|---|
| `SESSION_TOKEN_PREFLIGHT_RETRIES` | unset -> `0` (single preflight, no refresh retry) | `RUNTIME_SESSION_TOKEN_PREFLIGHT_RETRIES` | Explicit requirement (Issue #7772 spec: bounded retry / fail fast) + pending measurement | Spec requires token missing/invalid to be detected at startup preflight with bounded retry instead of a long 401 wait. Until recovery-latency measurement establishes a budget, unset disables retries rather than imposing an unverified count. |
| `SESSION_TOKEN_PREFLIGHT_BACKOFF_SECONDS` | unset -> `0.0s` (no sleep) | `RUNTIME_SESSION_TOKEN_PREFLIGHT_BACKOFF_SECONDS` | Explicit requirement (Issue #7772 spec: bound extra wait) + pending measurement | Paired with retries; without a measured budget unset applies no backoff sleep instead of an unsourced interval. Final values await measurement of token sync recovery latency and acceptable ACP startup delay. |

## Verification
- Both values are resolved at module import through env overrides; unset,
  invalid, or out-of-range values fall back to the disabled placeholder
  (`0` retries / `0.0s` backoff).
- `tests/runtime/test_issue_7772_session_token_preflight.py` covers retry
  counts on worker and direct paths (explicitly configured in tests).
- Pending measurement is tracked in `docs/issue-7772/pending-values.md`.
