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


def _env_choice(name: str, default: int, choices: tuple[int, ...]) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value in choices else default


def _env_float(name: str, default: float, *, minimum: float = 0.1) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value >= minimum else default


REQUEST_CAPTURE_BYTES = _env_int("GRAPE_AUDIT_REQUEST_CAPTURE_BYTES", 8192)
RESPONSE_CAPTURE_BYTES = _env_int("GRAPE_AUDIT_RESPONSE_CAPTURE_BYTES", 16384)

RETENTION_BATCH_SIZE = _env_int("GRAPE_AUDIT_RETENTION_BATCH_SIZE", 200)

QUERY_MAX_LIMIT = _env_int("GRAPE_AUDIT_QUERY_MAX_LIMIT", 100)
QUERY_DEFAULT_LIMIT = _env_int("GRAPE_AUDIT_QUERY_DEFAULT_LIMIT", 50)

MASK_TEXT_MAX_CHARS = _env_int("GRAPE_AUDIT_MASK_TEXT_MAX_CHARS", 6000)

WRITE_RETRIES = _env_int("GRAPE_AUDIT_WRITE_RETRIES", 5)

QUEUE_DRAIN_INTERVAL_SECONDS = _env_float("GRAPE_AUDIT_QUEUE_DRAIN_INTERVAL_SECONDS", 60.0)

QUERY_VALUES_MAX_ITEMS = _env_int("GRAPE_AUDIT_QUERY_VALUES_MAX_ITEMS", 100)
QUERY_VALUE_MAX_CHARS = _env_int("GRAPE_AUDIT_QUERY_VALUE_MAX_CHARS", 6000)

QUEUE_BATCH_SIZE = _env_int("GRAPE_AUDIT_QUEUE_BATCH_SIZE", 200)

IP_HASH_ITERATIONS = _env_int("GRAPE_AUDIT_IP_HASH_ITERATIONS", 120000)
IP_HASH_BYTES = _env_int("GRAPE_AUDIT_IP_HASH_BYTES", 16)
IP_HASH_CACHE_SIZE = _env_int("GRAPE_AUDIT_IP_HASH_CACHE_SIZE", 2048)
IPV4_MASK_PREFIX = _env_choice("GRAPE_AUDIT_IPV4_MASK_PREFIX", 24, (24, 32))
IPV6_MASK_PREFIX = _env_choice(
    "GRAPE_AUDIT_IPV6_MASK_PREFIX", 48, (48, 64, 80, 96, 112, 128)
)
IP_KEYWORD_MAX_CANDIDATES = _env_int("GRAPE_AUDIT_IP_KEYWORD_MAX_CANDIDATES", 256)
