from __future__ import annotations

DEFAULT_BACKOFF_BASE_SECONDS = 60
DEFAULT_BACKOFF_CAP_SECONDS = 1800


def next_consecutive(prev_error_code: str, prev_consecutive, error_code: str) -> int:
    prev_code = str(prev_error_code or "")
    prev_n = int(prev_consecutive or 0)
    return (prev_n + 1) if prev_code == str(error_code or "") else 1


def compute_backoff_seconds(consecutive, base_seconds=DEFAULT_BACKOFF_BASE_SECONDS,
                            cap_seconds=DEFAULT_BACKOFF_CAP_SECONDS) -> int:
    n = int(consecutive or 0)
    if n <= 0:
        return 0
    base = max(int(base_seconds or DEFAULT_BACKOFF_BASE_SECONDS), 1)
    cap = max(int(cap_seconds or DEFAULT_BACKOFF_CAP_SECONDS), 1)
    return min(base * (2 ** (n - 1)), cap)
