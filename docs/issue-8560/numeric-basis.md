# Numeric Basis — Issue #8560 (VCS readback guard)

All numeric constants in VCS readback caching and issue route timeout paths.

| Constant | File:Line | Default | Env Name | Source |
|----------|-----------|---------|----------|--------|
| `_ISSUE_READBACK_TTL_DEFAULT` | vcs/api_client.py:169 | 60.0 | `GRAPE_VCS_ISSUE_READBACK_TTL_SECONDS` | Issue #8560原文："加 30~60s 正缓存"。60s 在 30~60 区间内，env 可覆盖。 |
| `_ISSUE_READBACK_MAX_ENTRIES_DEFAULT` | vcs/api_client.py:172 | 128 | `GRAPE_VCS_ISSUE_READBACK_MAX_ENTRIES` | Python stdlib `functools.lru_cache` 默认 `maxsize=128`（https://docs.python.org/3/library/functools.html#functools.lru_cache）。Issue #8560 要求"有界条目"，128 作为具名厂商文档默认。 |
| `_VCS_ISSUE_READBACK_TIMEOUT_DEFAULT` | routes/issues.py:7176 | 2.0 | `GRAPE_VCS_ISSUE_READBACK_TIMEOUT_SECONDS` | Issue #8560原文："硬超时 2s：单次外部 VCS 请求超时 2s，且整个回读总耗时预算 2s"。 |
| `timeout=30.0` | routes/issues.py:6320 | 30.0 | (hardcoded) | Pre-existing baseline, not introduced by this PR. Present in merge-base `2a6cb8f9` at line 6318. |
| `timeout=30.0` | pipeline/event_pipeline.py:8540 | 30.0 | (hardcoded) | Pre-existing baseline, not introduced by this PR. Present in merge-base `2a6cb8f9`. |
| `_VCS_LOOKUP_POOL_SIZE_MAX` | routes/issues.py:7230 | 32 | (clamped via env) | Python stdlib `ThreadPoolExecutor` 默认上限 `min(32, os.cpu_count()+4)`（https://docs.python.org/3/library/concurrent.futures.html#concurrent.futures.ThreadPoolExecutor）。32 是 stdlib 文档上限。 |

Removed defaults (no valid source):
- `_ISSUE_READBACK_TTL_MAX = 3600.0`: removed upper bound; TTL now only validated finite/positive.
- min entries 100: removed floor guard; entries now only `max(1, raw)`.
- TTL min 0.001: removed floor guard; TTL passed as-is when explicitly provided.
- `_VCS_ISSUE_READBACK_TIMEOUT_MAX = 60.0`: removed upper bound; timeout only validated finite/positive.
- `_VCS_LOOKUP_POOL_SIZE_DEFAULT = 4`: removed; when `GRAPE_VCS_LOOKUP_POOL_SIZE` env not set, `max_workers` is not passed to `ThreadPoolExecutor`, using stdlib default `min(32, os.cpu_count()+4)`.
- `_sync_missing_issue_row` `timeout=30.0`: removed default; now uses `_vcs_issue_readback_timeout_seconds()` (Issue #8560 2s budget) when not explicitly provided.
