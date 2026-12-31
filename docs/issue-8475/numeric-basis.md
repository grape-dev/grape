# Numeric Basis — Issue #8475 (task verdict contract)

Truncation constants in task verdict and service completion paths.

All truncation is opt-in via environment variables. When the env var is not set,
no truncation is applied. When set to a positive integer, text is truncated to
that length. No magic default truncation limits are introduced.

| Constant | File:Line | Env Name | Source |
|----------|-----------|----------|--------|
| `opt_truncate(reason, ...)` | task_verdict.py:97 | `GRAPE_TASK_VERDICT_REASON_MAX` | Issue #8475 requires blocked_reason field in verdict contract but does not specify a truncation limit. No DB column width constraint found. Opt-in truncation. |
| `opt_truncate(resume_entry, ...)` | task_verdict.py:99 | `GRAPE_TASK_VERDICT_RESUME_MAX` | Issue #8475 requires resume_entry field. No truncation limit specified. Opt-in truncation. |
| `opt_truncate(result, ...)` | engine/service.py:10304 | `GRAPE_TASK_FAILURE_RESULT_MAX` | Failure result text for blocked verdict. No truncation limit specified in Issue. Opt-in truncation. |

Helper: `src/kernel/opt_truncate.py` — `opt_truncate(text, env_name)` returns
text unchanged when env not set; truncates to `int(env_value)` when set to a
positive integer.
