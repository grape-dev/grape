import importlib.util
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from src.kernel.runtime_claim_hint import V1_CLAIM_ROUTES

PROBE = Path(__file__).resolve().parents[2] / "scripts" / "probe" / "route_contract_probe.py"
DEPLOY = Path(__file__).resolve().parents[2] / "deploy"

CLAIM_PATHS = V1_CLAIM_ROUTES


def test_claim_routes_share_single_source_with_mgmt_fallback():
    spec = importlib.util.spec_from_file_location("route_contract_probe", PROBE)
    assert spec and spec.loader
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    assert tuple(probe.CLAIM_ROUTES) == tuple(V1_CLAIM_ROUTES)


def _run(args, env_extra):
    env = dict(os.environ)
    env.update(env_extra)
    return subprocess.run([sys.executable, str(PROBE), *args],
                          capture_output=True, text=True, env=env, timeout=120)


class _ClaimFallbackStub(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/openapi.json"):
            self._json(200, {"paths": {p: {"post": {}} for p in CLAIM_PATHS}})
            return
        self._json(405, {"detail": "Method Not Allowed"})

    def _json(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


@pytest.fixture()
def four_role_stubs():
    servers = [ThreadingHTTPServer(("127.0.0.1", 0), _ClaimFallbackStub) for _ in range(4)]
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in servers]
    for t in threads:
        t.start()
    try:
        yield {
            role: srv.server_address[1]
            for role, srv in zip(("mgmt", "event", "worker", "insight"), servers)
        }
    finally:
        for s in servers:
            s.shutdown()
            s.server_close()


def test_probe_fails_loud_when_all_processes_unreachable(tmp_path):
    conf = tmp_path / "nginx.conf"
    conf.write_text(
        "upstream grape_server {\n    server 127.0.0.1:39991;\n}\n"
        "server {\n    listen 443;\n    location / {\n        proxy_pass http://grape_server;\n    }\n}\n",
        encoding="utf-8",
    )
    r = _run(["--conf", str(conf)],
             {"GRAPE_PROBE_PORTS": "mgmt=39981,event=39982,worker=39983,insight=39984"})
    assert r.returncode != 0, r.stdout
    assert "liveness" in r.stdout
    assert "RESULT: PASS" not in r.stdout


def test_probe_reports_single_config_mismatch_when_ports_disagree(tmp_path):
    conf = tmp_path / "nginx.conf"
    conf.write_text(
        "upstream grape_server {\n    server 127.0.0.1:39982;\n}\n"
        "upstream grape_event_server {\n    server 127.0.0.1:39982;\n}\n"
        "server {\n    listen 443;\n    location / {\n        proxy_pass http://grape_server;\n    }\n}\n",
        encoding="utf-8",
    )
    r = _run(["--conf", str(conf)],
             {"GRAPE_PROBE_PORTS": "mgmt=39981,event=39982,worker=39983,insight=39984"})
    assert r.returncode != 0, r.stdout
    assert "config-mismatch" in r.stdout
    assert r.stdout.count("config-mismatch") <= 2


def test_claim_route_drift_not_masked_by_structured_405(tmp_path, four_role_stubs):
    m, e, w, i = (four_role_stubs[r] for r in ("mgmt", "event", "worker", "insight"))
    conf = tmp_path / "nginx.conf"
    conf.write_text(
        f"upstream grape_server {{\n    server 127.0.0.1:{m};\n}}\n"
        f"upstream grape_event_server {{\n    server 127.0.0.1:{e};\n}}\n"
        f"upstream grape_worker_server {{\n    server 127.0.0.1:{w};\n}}\n"
        f"upstream grape_insight_server {{\n    server 127.0.0.1:{i};\n}}\n"
        "server {\n    listen 443;\n"
        "    location /api/runtime/ {\n        proxy_pass http://grape_server;\n    }\n"
        "    location / {\n        proxy_pass http://grape_server;\n    }\n}\n",
        encoding="utf-8",
    )
    r = _run(["--conf", str(conf)],
             {"GRAPE_PROBE_PORTS": f"mgmt={m},event={e},worker={w},insight={i}"})
    assert r.returncode != 0, r.stdout
    assert "RESULT: PASS" not in r.stdout
    drift = [ln for ln in r.stdout.splitlines() if "claim-route-drift" in ln]
    assert len(drift) == len(CLAIM_PATHS), r.stdout
    for path in CLAIM_PATHS:
        assert any(path in ln for ln in drift), r.stdout


@pytest.mark.parametrize("conf_name", [
    "nginx-grape.conf",
    "nginx-grape-compose.conf",
    "nginx-grape-four-process.conf",
    "nginx-grape-cluster.conf",
])
def test_deploy_templates_route_all_v1_claim_paths_to_worker(conf_name):
    r = _run(["--conf", str(DEPLOY / conf_name)],
             {"GRAPE_PROBE_PORTS": "mgmt=39981,event=39982,worker=39983,insight=39984"})
    assert "claim-route-drift" not in r.stdout, r.stdout


def test_probe_accepts_digit_id_claim_conf(tmp_path, four_role_stubs):
    m, e, w, i = (four_role_stubs[r] for r in ("mgmt", "event", "worker", "insight"))
    conf = tmp_path / "nginx.conf"
    conf.write_text(
        f"upstream grape_server {{\n    server 127.0.0.1:{m};\n}}\n"
        f"upstream grape_event_server {{\n    server 127.0.0.1:{e};\n}}\n"
        f"upstream grape_worker_server {{\n    server 127.0.0.1:{w};\n}}\n"
        f"upstream grape_insight_server {{\n    server 127.0.0.1:{i};\n}}\n"
        "server {\n    listen 443;\n"
        "    location ~ ^/api/runtime/runtimes/[0-9]+/tasks/(claim|claim-bound|claim-by-tag/[^/]+|claim-by-tag-bound/[^/]+)$ {\n"
        "        proxy_pass http://grape_worker_server;\n    }\n"
        "    location / {\n        proxy_pass http://grape_server;\n    }\n}\n",
        encoding="utf-8",
    )
    r = _run(["--conf", str(conf)],
             {"GRAPE_PROBE_PORTS": f"mgmt={m},event={e},worker={w},insight={i}"})
    assert r.returncode == 0, r.stdout
    assert "claim-route-drift" not in r.stdout