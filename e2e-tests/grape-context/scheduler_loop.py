#!/usr/bin/env python3
"""Second scheduler process used to exercise cross-process concurrency."""
from __future__ import annotations

import os
import time


def main() -> None:
    from src.api import contracts_wiring
    from src.api.grape_context_wiring import get_service

    contracts_wiring.bind_all(replace=True)
    interval = float(os.environ.get("GRAPE_CONTEXT_SCAN_INTERVAL_SECONDS", "1") or 1)
    service = get_service()
    while True:
        try:
            service.due_scan()
        except Exception as exc:
            print(f"[e2e-scheduler2] due scan failed: {exc}", flush=True)
        time.sleep(max(0.2, interval))


if __name__ == "__main__":
    main()
