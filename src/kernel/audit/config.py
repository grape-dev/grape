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

# 既有配置：基线已存在该常量并在 .env.example 登记为 5。
WRITE_RETRIES = _env_int("GRAPE_AUDIT_WRITE_RETRIES", 5)
# 审计串行锁等待与写入重试退避：固定命名常量（项目设计记录 rationale 见 docs/issue-8322/spec.md「数值出处」）。
# 锁等待 3s 与 5 次重试配套，避免 mgmt 请求在锁争用下无限挂起；
# 写入重试线性退避 50ms→250ms（AUDIT_RETRY_BACKOFF_MAX_SECONDS 封顶）。
AUDIT_LOCK_WAIT_SECONDS = 3.0
AUDIT_RETRY_BACKOFF_BASE_SECONDS = 0.05
AUDIT_RETRY_BACKOFF_MAX_SECONDS = 0.25

QUEUE_DRAIN_INTERVAL_SECONDS = _env_float("GRAPE_AUDIT_QUEUE_DRAIN_INTERVAL_SECONDS", 60.0)

QUERY_VALUES_MAX_ITEMS = _env_int("GRAPE_AUDIT_QUERY_VALUES_MAX_ITEMS", 100)
QUERY_VALUE_MAX_CHARS = _env_int("GRAPE_AUDIT_QUERY_VALUE_MAX_CHARS", 6000)

QUEUE_BATCH_SIZE = _env_int("GRAPE_AUDIT_QUEUE_BATCH_SIZE", 200)

IPV4_MASK_PREFIX = _env_choice("GRAPE_AUDIT_IPV4_MASK_PREFIX", 32, (24, 32))
IPV6_MASK_PREFIX = _env_choice(
    "GRAPE_AUDIT_IPV6_MASK_PREFIX", 128, (48, 64, 80, 96, 112, 128)
)
