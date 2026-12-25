"""Issue #7701：grape-context E2E 服务必须声明真实 healthcheck，兼容 Compose v2.29 的 up --wait。"""
import importlib.util
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "e2e-tests" / "grape-context" / "compose.e2e.yaml"
SCHEDULER = ROOT / "e2e-tests" / "grape-context" / "scheduler_loop.py"


def _load_scheduler_loop():
    spec = importlib.util.spec_from_file_location("e2e_scheduler_loop", SCHEDULER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _get(port: int, path: str) -> int:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
            resp.read()
            return resp.status
    except urllib.error.HTTPError as exc:
        exc.read()
        return exc.code


def test_every_compose_service_has_real_healthcheck():
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    for name, svc in services.items():
        healthcheck = svc.get("healthcheck") or {}
        assert not healthcheck.get("disable"), f"{name}: healthcheck.disable breaks up --wait on Compose v2.29"
        assert healthcheck.get("test"), f"{name}: missing healthcheck test"

    assert "127.0.0.1:8000/health" in " ".join(services["mock"]["healthcheck"]["test"])
    assert "127.0.0.1:18080/health" in " ".join(services["scheduler2"]["healthcheck"]["test"])


def test_scheduler_health_reflects_scan_freshness():
    sl = _load_scheduler_loop()
    server = sl.health_server(0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Neither the sentinel (no completed scan) nor an expired timestamp may read as fresh.
        assert _get(port, "/health") == 503
        sl._last_scan_at = time.monotonic() - (sl._stale_seconds + 5)
        assert _get(port, "/health") == 503
        # A due_scan() may legitimately outlast _stale_seconds; the running scan stays healthy.
        sl._scan_in_progress = True
        assert _get(port, "/health") == 200
        sl._scan_in_progress = False
        sl._last_scan_at = time.monotonic()
        assert _get(port, "/health") == 200
        assert _get(port, "/other") == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)