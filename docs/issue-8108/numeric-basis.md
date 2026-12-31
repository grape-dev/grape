# Numeric Basis — Issue #8108 (chat analyze-image security)

All numeric constants in `src/domains/runtime/routes/chat.py` related to the
analyze-image feature, with source evidence and env override.

| Constant | File:Line | Default | Env Name | Source |
|----------|-----------|---------|----------|--------|
| `_ANALYZE_IMAGE_MAX_BYTES` | chat.py:323-324 | 10*1024*1024 (10MiB) | `GRAPE_CHAT_ANALYZE_IMAGE_MAX_BYTES` | Issue #8108原文："严格流式大小上限（如 10MB）"。10MiB 作为 Issue 要求的建议上限。 |
| `_ANALYZE_IMAGE_TIMEOUT_SEC` | chat.py:325-326 | 10.0 | `GRAPE_CHAT_ANALYZE_IMAGE_TIMEOUT_SEC` | Issue #8108原文："显式设置连接/读取超时（如 10s）"。10s 作为 Issue 要求的建议超时。 |

Disabled by default (no valid source for default value; env must be set to enable):

| Constant | File:Line | Default | Env Name | Source |
|----------|-----------|---------|----------|--------|
| `_ANALYZE_IMAGE_RATE_LIMIT` | chat.py:341 | 0 (disabled) | `GRAPE_CHAT_ANALYZE_IMAGE_RATE_LIMIT` | Issue #8108 requires "按用户/IP 的频率限制" but does not specify a numeric value. Default disabled; deployments must set env to enable rate limiting. |
| `_ANALYZE_IMAGE_RATE_WINDOW_SEC` | chat.py:342 | 0.0 (disabled) | `GRAPE_CHAT_ANALYZE_IMAGE_RATE_WINDOW_SEC` | No Issue-specified value; no standard or external source for a default window. Default disabled; deployments must set env to enable. |
| `_ANALYZE_RATE_MAX_KEYS` | chat.py:345 | 0 (disabled) | `GRAPE_CHAT_ANALYZE_RATE_MAX_KEYS` | No Issue-specified value; no external source for a default key cap. Default disabled; deployments must set env to enable. |
| `_THUMB_CACHE_MAX` | chat.py:348 | 0 (disabled) | `GRAPE_CHAT_THUMB_CACHE_MAX` | Optional thumbnail cache. Default disabled; set env to enable. No valid source for a default cache size. |
| `_LIVE_CONV_CACHE_TTL_SEC` | chat.py:351 | 0.0 (disabled) | `GRAPE_CHAT_LIVE_CONV_CACHE_TTL_SEC` | Optional live conversation cache. Default disabled; set env to enable. No valid source for a default TTL. |
| `_LIVE_CONV_CACHE_MAX` | chat.py:352 | 0 (disabled) | `GRAPE_CHAT_LIVE_CONV_CACHE_MAX` | Optional live conversation cache. Default disabled; set env to enable. No valid source for a default cache size. |

Rate limiting requires all three envs (`GRAPE_CHAT_ANALYZE_IMAGE_RATE_LIMIT`,
`GRAPE_CHAT_ANALYZE_IMAGE_RATE_WINDOW_SEC`, `GRAPE_CHAT_ANALYZE_RATE_MAX_KEYS`)
to be explicitly set to positive values; if any is missing, invalid, or ≤0 the
rate limiter is disabled. Live conversation cache requires both
`GRAPE_CHAT_LIVE_CONV_CACHE_TTL_SEC` and `GRAPE_CHAT_LIVE_CONV_CACHE_MAX` to be
positive; otherwise the cache is bypassed and direct DB lookup is used.
Thumbnail cache requires `GRAPE_CHAT_THUMB_CACHE_MAX` > 0.

Enablement values are undecided — pending business decision and load testing.

Security guards always active (from Issue #8108原文):
- Authentication dependency (`get_current_user_or_api_key`) always enforced.
- SSRF host allowlist always enforced (`_host_allowed_for_analyze`).
- Download timeout (`_ANALYZE_IMAGE_TIMEOUT_SEC`) and size limit
  (`_ANALYZE_IMAGE_MAX_BYTES`) always enforced.
- Image MIME/magic-bytes validation always enforced.
