#!/usr/bin/env python3
from __future__ import annotations

import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HEALTH_HOST = "127.0.0.1"
HEALTH_PORT = 18080
_last_scan_at: float | None = None
_scan_in_progress = False
_stale_seconds = 30.0


def health_server(port: int = HEALTH_PORT) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((HEALTH_HOST, port), _HealthHandler)


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path != "/health":
            self.send_response(404)
            self.end_headers()
            return
        if _scan_in_progress or (
            _last_scan_at is not None
            and time.monotonic() - _last_scan_at <= _stale_seconds
        ):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
            return
        self.send_response(503)
        self.end_headers()

    def log_message(self, format: str, *args) -> None:
        pass


def main() -> None:
    global _last_scan_at, _stale_seconds, _scan_in_progress

    from src.api import contracts_wiring
    from src.api.grape_context_wiring import get_service

    contracts_wiring.bind_all(replace=True)
    interval = float(os.environ.get("GRAPE_CONTEXT_SCAN_INTERVAL_SECONDS", "1") or 1)
    _stale_seconds = max(30.0, interval * 10)
    service = get_service()
    threading.Thread(
        target=health_server().serve_forever, daemon=True
    ).start()
    while True:
        _scan_in_progress = True
        try:
            service.due_scan()
            _last_scan_at = time.monotonic()
        except Exception as exc:
            print(f"[e2e-scheduler2] due scan failed: {exc}", flush=True)
        finally:
            _scan_in_progress = False
        time.sleep(max(0.2, interval))


if __name__ == "__main__":
    main()
