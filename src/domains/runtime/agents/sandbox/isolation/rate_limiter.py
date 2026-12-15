from __future__ import annotations

import logging
import threading
import time
from collections import deque

log = logging.getLogger("devops-bot")

_DEFAULT_MAX_RPM = 100
_DEFAULT_MAX_BYTES = 100 * 1024 * 1024


class RateLimiter:

    def __init__(self, task_id: str,
                 max_requests_per_minute: int = _DEFAULT_MAX_RPM,
                 max_total_bytes: int = _DEFAULT_MAX_BYTES):
        self._task_id = task_id
        self._max_rpm = max_requests_per_minute
        self._max_bytes = max_total_bytes
        self._request_counts: dict[str, deque] = {}
        self._total_bytes = 0
        self._lock = threading.Lock()

    def check_request(self, host: str) -> tuple[bool, str]:
        now = time.monotonic()
        with self._lock:
            timestamps = self._request_counts.get(host)
            if timestamps is None:
                timestamps = deque()
                self._request_counts[host] = timestamps
            while timestamps and now - timestamps[0] >= 60:
                timestamps.popleft()
            if len(timestamps) >= self._max_rpm:
                return False, f"rate limit exceeded: {len(timestamps)}/min for {host}"
            timestamps.append(now)
            return True, "ok"

    def check_bytes(self, byte_count: int) -> tuple[bool, str]:
        with self._lock:
            self._total_bytes += byte_count
            if self._total_bytes > self._max_bytes:
                return False, f"byte limit exceeded: {self._total_bytes}/{self._max_bytes}"
            return True, "ok"
