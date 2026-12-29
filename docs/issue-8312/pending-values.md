# Issue #8312 Runtime Configuration (No Hardcoded Final Defaults)

All runtime knobs introduced by Issue #8312 are read from environment variables.
When an optional variable is not set, the code uses a safe non-numeric behavior
(disabled cache/throttle, or existing repository baseline constants for cache maxima).

| Purpose | Environment variable | When unset |
|---|---|---|
| Global bot config cache TTL | `GRAPE_GLOBAL_BOT_CONFIG_CACHE_TTL` | Reuse existing baseline repo-bot cache TTL |
| Global bot negative cache TTL | `GRAPE_GLOBAL_BOT_CONFIG_CACHE_NEG_TTL` | Reuse existing baseline repo-bot cache TTL |
| Global bot config cache max entries | `GRAPE_GLOBAL_BOT_CONFIG_CACHE_MAX` | Reuse existing baseline repo-bot cache max entries |
| Identity audit dedupe TTL | `GRAPE_USER_IDENTITY_AUDIT_TTL` | Reuse existing baseline repo-bot cache TTL |
| Identity audit dedupe max entries | `GRAPE_USER_IDENTITY_AUDIT_MAX` | Reuse existing baseline repo-bot cache max entries |
| Batch repair throttle | `GRAPE_IDENTITY_REPAIR_THROTTLE_SECONDS` | 0 (disabled; execute repair runs asynchronously) |
| Auto-upgrade blocked delay | `GRAPE_AUTO_UPGRADE_BLOCK_DELAY_SECONDS` | 0 (disabled) |
| Auto-upgrade success delay | `GRAPE_AUTO_UPGRADE_SUCCESS_DELAY_SECONDS` | 0 (disabled) |
| Blocked list default limit | `GRAPE_BLOCKED_LIST_DEFAULT_LIMIT` | 0 (no default truncation) |
| Blocked list max limit | `GRAPE_BLOCKED_LIST_MAX_LIMIT` | 0 (no upper limit) |
| Metric outcome label max chars | `GRAPE_AGENT_IDENTITY_METRIC_LABEL_MAX_CHARS` | No truncation |
| Comment identity audit lookback seconds | `GRAPE_COMMENT_AUDIT_LOOKBACK_SECONDS` | 86400 (24h 观察窗) |

All values remain subject to production measurement before operators choose to set
explicit non-zero limits; no unverified numeric default is baked into the code.