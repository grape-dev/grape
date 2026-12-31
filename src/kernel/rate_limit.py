from __future__ import annotations

import math
import time
from collections import deque


def consume_sliding_window(keys, *, limit: int, window: float, store: dict,
                           lock, max_keys: int, now: float | None = None) -> tuple[bool, int]:
    unique_keys = list(dict.fromkeys(str(k) for k in keys))
    current = time.monotonic() if now is None else float(now)
    cutoff = current - window
    with lock:
        missing = [key for key in unique_keys if key not in store]
        if missing:
            if len(store) + len(missing) > max_keys:
                stale = [k for k, v in store.items()
                         if not v or v[-1] <= cutoff]
                for stale_key in stale:
                    store.pop(stale_key, None)
            if len(store) + len(missing) > max_keys:
                return False, max(1, int(math.ceil(window)))
            for key in missing:
                store[key] = deque()
        for key in unique_keys:
            dq = store[key]
            while dq and dq[0] <= cutoff:
                dq.popleft()
        retry_after = 0
        for key in unique_keys:
            dq = store[key]
            if len(dq) >= limit:
                wait = max(1, int(math.ceil(window - (current - dq[0]))))
                retry_after = max(retry_after, wait)
        if retry_after:
            return False, retry_after
        for key in unique_keys:
            store[key].append(current)
        return True, 0