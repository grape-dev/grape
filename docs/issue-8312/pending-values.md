# Issue #8312 Pending Numeric Values

## Pending values (INSUFFICIENT DATA TO VERIFY)

| Variable | Current default | Location | Measurement needed | Status |
|---|---:|---|---|---|
| `_GLOBAL_BOT_CONFIG_CACHE_TTL` | 5.0 s | `src/kernel/token_resolver.py` | Global bot configuration change frequency and cache staleness tolerance | INSUFFICIENT DATA TO VERIFY |
| `_GLOBAL_BOT_CONFIG_CACHE_NEG_TTL` | 1.0 s | `src/kernel/token_resolver.py` | Global bot unconfigured-state change frequency and negative cache staleness tolerance | INSUFFICIENT DATA TO VERIFY |
| `_GLOBAL_BOT_CONFIG_CACHE_MAX` | 256 | `src/kernel/token_resolver.py` | Global bot configuration cache entry scale and memory budget | INSUFFICIENT DATA TO VERIFY |
| `_USER_IDENTITY_AUDIT_TTL` | 60.0 s | `src/kernel/token_resolver.py` | Identity fallback event frequency and audit completeness requirement | INSUFFICIENT DATA TO VERIFY |
| `_USER_IDENTITY_AUDIT_MAX` | 1024 | `src/kernel/token_resolver.py` | Identity audit dedupe key scale and memory budget | INSUFFICIENT DATA TO VERIFY |
| `REPAIR_THROTTLE_SECONDS` | 0.2 s | `src/domains/mgmt/user/repo_manager.py` | Upstream 429 rate-limit threshold and per-invite/permission-probe latency distribution | INSUFFICIENT DATA TO VERIFY |
| `AUTO_UPGRADE_BLOCK_DELAY_SECONDS` | 0.5 s | `src/domains/mgmt/user/db.py` | Upstream 429 rate-limit threshold and per-permission-probe latency distribution | INSUFFICIENT DATA TO VERIFY |
| `AUTO_UPGRADE_SUCCESS_DELAY_SECONDS` | 1.0 s | `src/domains/mgmt/user/db.py` | Upstream 429 rate-limit threshold and per-upgrade write latency distribution | INSUFFICIENT DATA TO VERIFY |
| `BLOCKED_LIST_DEFAULT_LIMIT` | 200 | `src/domains/mgmt/routes/repos.py` | Blocked repository scale distribution and response-size budget | INSUFFICIENT DATA TO VERIFY |
| `BLOCKED_LIST_MAX_LIMIT` | 500 | `src/domains/mgmt/routes/repos.py` | Blocked repository scale distribution and response-size budget | INSUFFICIENT DATA TO VERIFY |
