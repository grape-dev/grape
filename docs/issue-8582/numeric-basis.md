# Numeric Basis — Issue #8582 (token resolver error truncation)

All numeric truncation constants in `src/kernel/token_resolver.py` related to
error message and attribution detail truncation, with source evidence and env override.

Env-configurable via `src/kernel/opt_truncate.py`, unset = no truncation (full text):

| Constant | File:Line | Former default | Env Name | Source |
|----------|-----------|----------------|----------|--------|
| error detail truncation | token_resolver.py:434 | 240 | `TOKEN_ERROR_DETAIL_LIMIT` | No valid source for 240-char limit. Default: no truncation (full error detail). Deployments may set env to cap error message length. |
| error message truncation | token_resolver.py:486,717,746,802,883,900 | 180 | `TOKEN_ERROR_MSG_LIMIT` | No valid source for 180-char limit. Default: no truncation (full error message). Deployments may set env to cap. |
| attribution detail truncation | token_resolver.py:1041,1068 | 500 | `TOKEN_ATTRIBUTION_DETAIL_LIMIT` | No valid source for 500-char limit. Default: no truncation (full attribution detail). Deployments may set env to cap. |

All truncation points use `opt_truncate(text, env_name)` which returns the full
text when the env var is not set or invalid. No default truncation is applied.
