# Numeric Basis — Issue #8488 (A2A cross-pipeline handoff timeout)

Error reason truncation for #8488 cross-pipeline handoff timeout and
duplicate-response handling.

All truncation is opt-in via environment variable
`GRAPE_A2A_TIMEOUT_REASON_MAX`. When the env var is not set, no truncation is
applied. When set to a positive integer, text is truncated to that length.
No magic default truncation limit is introduced.

| Constant | File:Line | Env Name | Source |
|----------|-----------|----------|--------|
| `opt_truncate(str(_toe), ...)` | a2a_dispatch.py:5158 | `GRAPE_A2A_TIMEOUT_REASON_MAX` | Issue #8488 requires timeout error handling but does not specify a truncation limit. Opt-in truncation. |
| `opt_truncate(str(_toe), ...)` | a2a_dispatch.py:5171 | `GRAPE_A2A_TIMEOUT_REASON_MAX` | Same as above. Reason field in dispatch failure event. |
| `opt_truncate(str(_to), ...)` | routes/webhook.py:3638 | `GRAPE_A2A_TIMEOUT_REASON_MAX` | Same as above. Log warning for A2A #8488 cross-pipeline handoff dispatch timeout. |
| `opt_truncate(str(_to), ...)` | routes/webhook.py:3645 | `GRAPE_A2A_TIMEOUT_REASON_MAX` | Same as above. Reason field in `accepted_unconfirmed` dispatch response. |

Helper: `src/kernel/opt_truncate.py` — shared with Issue #8475.
