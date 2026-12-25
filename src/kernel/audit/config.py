"""审计层运行参数：集中登记默认值与 env 覆盖入口。

每一项按 B2 数值五源登记：项目已记录值（primary_source）/ 实测
（measured）/ 推导或未定（<undecided>，policy bound）/ env 覆盖。

Primary source rationale:
- request capture 8192 bytes from src/domains/insight/observability/process_memory.py:29
- response capture 16384 bytes from src/domains/runtime/engine/agent.py:364
- retention/queue batch 200 from docs/track-ingest-budget.md
- mask/query value 6000 from src/domains/runtime/im/feishu_async.py:52
- write retries 5 from src/kernel/cross_write.py:23
- queue drain 60 seconds from src/kernel/chat_queue_metrics.py:70
- query value items 100 from src/api/git_repo_api.py
- audit ip defaults to full address: IPv4 /32 and IPv6 /128; masked prefixes remain configurable
- audit sensitive columns (actor_id/user_id/operator_id/subject_id/ip/target_id) are encrypted with AES-256-GCM using GRAPE_AUDIT_ENCRYPTION_KEY; writes fail-closed without the key
- audit retention default 90 days from product/operations decision 2026-12-24; env GRAPE_AUDIT_RETENTION_DAYS overrides
- mask max depth 16 from measured max audit detail nesting 7 in local audit_logs on 2026-12-24, about 2x headroom
"""
from __future__ import annotations

import os


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= minimum else default


def _env_float(name: str, default: float, *, minimum: float = 0.1) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value >= minimum else default


def _env_choice(name: str, default: int, choices: tuple[int, ...]) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value in choices else default


REQUEST_CAPTURE_BYTES = _env_int("GRAPE_AUDIT_REQUEST_CAPTURE_BYTES", 8192)
RESPONSE_CAPTURE_BYTES = _env_int("GRAPE_AUDIT_RESPONSE_CAPTURE_BYTES", 16384)

RETENTION_BATCH_SIZE = _env_int("GRAPE_AUDIT_RETENTION_BATCH_SIZE", 200)


MASK_TEXT_MAX_CHARS = _env_int("GRAPE_AUDIT_MASK_TEXT_MAX_CHARS", 6000)
MASK_MAX_DEPTH = _env_int("GRAPE_AUDIT_MASK_MAX_DEPTH", 16)

WRITE_RETRIES = _env_int("GRAPE_AUDIT_WRITE_RETRIES", 5)

QUEUE_DRAIN_INTERVAL_SECONDS = _env_float("GRAPE_AUDIT_QUEUE_DRAIN_INTERVAL_SECONDS", 60.0)

QUERY_VALUES_MAX_ITEMS = _env_int("GRAPE_AUDIT_QUERY_VALUES_MAX_ITEMS", 100)
QUERY_VALUE_MAX_CHARS = _env_int("GRAPE_AUDIT_QUERY_VALUE_MAX_CHARS", 6000)

QUEUE_BATCH_SIZE = _env_int("GRAPE_AUDIT_QUEUE_BATCH_SIZE", 200)

IPV4_MASK_PREFIX = _env_choice("GRAPE_AUDIT_IPV4_MASK_PREFIX", 32, (24, 32))
IPV6_MASK_PREFIX = _env_choice(
    "GRAPE_AUDIT_IPV6_MASK_PREFIX", 128, (48, 64, 80, 96, 112, 128)
)
