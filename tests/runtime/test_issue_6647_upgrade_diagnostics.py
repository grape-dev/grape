"""Tests for Issue #6647 upgrade download diagnostics and decoupled status."""
from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
import subprocess
import threading


def test_sanitize_upgrade_url_strips_query_and_userinfo():
    from src.domains.runtime.engine.agent import _sanitize_upgrade_url

    assert _sanitize_upgrade_url("https://user:secret@example.com:8443/api/runtime/install?token=abc#frag") == (
        "https://example.com:8443/api/runtime/install"
    )
    assert _sanitize_upgrade_url("https://www.grapedev.cn/api/runtime/install") == (
        "https://www.grapedev.cn/api/runtime/install"
    )


def test_perform_upgrade_real_http_404_and_200_with_space_dir(tmp_path, monkeypatch, caplog):
    """End-to-end test using real curl + real bash against a local HTTP server."""
    from src.domains.runtime.engine import agent as ra

    install_dir = tmp_path / "grape worker space"
    install_dir.mkdir()
    (install_dir / "VERSION").write_text("0.3.4", encoding="utf-8")
    marker = install_dir / "upgraded.marker"

    monkeypatch.setattr(ra, "_own_install_dir", lambda: str(install_dir))
    monkeypatch.setattr(ra, "_read_local_worker_version", lambda: "0.3.4")

    mode = {"status": 404}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if mode["status"] == 404:
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b"not found")
                return
            script = (
                "#!/usr/bin/env bash\n"
                "set -e\n"
                'while [ $# -gt 0 ]; do\n'
                '  if [ "$1" = "--dir" ]; then shift; target="$1"; fi\n'
                '  shift\n'
                "done\n"
                'printf "upgraded:%s" "$target" > "$target/upgraded.marker"\n'
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Length", str(len(script)))
            self.end_headers()
            self.wfile.write(script)

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"

    try:
        state_404 = {}
        with caplog.at_level(logging.ERROR, logger="devops-bot"):
            ok_404 = asyncio.run(ra._perform_upgrade(
                f"{base_url}?token=secret", "tok", "dev-mac",
                current_version="0.3.4", target_version="0.3.5", attempt=2, upgrade_state=state_404,
            ))

        assert ok_404 is False
        assert not marker.exists()
        assert state_404["state"] == "failed"
        assert state_404["http_status"] == 404
        assert state_404["error_class"] == "permanent_4xx"
        msg = caplog.text
        assert "http=404" in msg
        assert "class=permanent_4xx" in msg
        assert "current=0.3.4" in msg
        assert "target=0.3.5" in msg
        assert "attempt=2" in msg
        assert str(install_dir) in msg
        assert "token=secret" not in msg
        assert "keeping current version" in msg

        mode["status"] = 200
        state_200 = {}
        ok_200 = asyncio.run(ra._perform_upgrade(
            base_url, "tok", "dev-mac",
            current_version="0.3.4", target_version="0.3.5", attempt=1, upgrade_state=state_200,
        ))
        assert ok_200 is True
        assert state_200["http_status"] == 200
        assert marker.read_text(encoding="utf-8") == f"upgraded:{install_dir}"
    finally:
        server.shutdown()
        server.server_close()


def test_perform_upgrade_network_error_is_transient(tmp_path, monkeypatch, caplog):
    from src.domains.runtime.engine import agent as ra

    monkeypatch.setattr(ra, "_own_install_dir", lambda: str(tmp_path))

    def fake_run(cmd, **kwargs):
        if cmd[0] == "curl":
            return subprocess.CompletedProcess(cmd, 6, stdout="000", stderr="Could not resolve host")
        raise AssertionError("must not execute install script")

    monkeypatch.setattr(subprocess, "run", fake_run)
    state = {}
    with caplog.at_level(logging.ERROR, logger="devops-bot"):
        ok = asyncio.run(ra._perform_upgrade(
            "https://www.grapedev.cn", "tok", upgrade_state=state,
        ))

    assert ok is False
    assert state["error_class"] == "transient"
    assert "class=transient" in caplog.text


def test_perform_upgrade_checksum_mismatch_refuses_execution(tmp_path, monkeypatch, caplog):
    from src.domains.runtime.engine import agent as ra

    install_dir = tmp_path / "ws"
    install_dir.mkdir()
    monkeypatch.setattr(ra, "_own_install_dir", lambda: str(install_dir))
    monkeypatch.setenv("CLOUD_WORKER_UPGRADE_INSTALL_SHA256", "0" * 64)

    def fake_run(cmd, **kwargs):
        if cmd[0] == "curl":
            out_idx = cmd.index("-o") + 1
            with open(cmd[out_idx], "wb") as f:
                f.write(b"#!/usr/bin/env bash\necho pwned\n")
            return subprocess.CompletedProcess(cmd, 0, stdout="200", stderr="")
        raise AssertionError(f"must not execute script on checksum mismatch: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    state = {}
    with caplog.at_level(logging.ERROR, logger="devops-bot"):
        ok = asyncio.run(ra._perform_upgrade("https://www.grapedev.cn", "tok", upgrade_state=state))

    assert ok is False
    assert state["error_class"] == "checksum_mismatch"
    assert "sha256 mismatch" in caplog.text
    assert "keeping current version" in caplog.text


def test_heartbeat_carries_decoupled_upgrade_status(monkeypatch):
    from src.domains.runtime.engine.client import RuntimeClient

    client = RuntimeClient("https://www.grapedev.cn", "tok")
    captured = {}

    async def fake_hb_session():
        return None

    async def fake_request(method, path, payload, **kwargs):
        captured["method"] = method
        captured["path"] = path
        captured["payload"] = payload
        return {"status": "ok"}

    monkeypatch.setattr(client, "_heartbeat_session", fake_hb_session)
    monkeypatch.setattr(client, "_request", fake_request)
    status = {"state": "backoff", "attempt": 1, "http_status": 404, "error_class": "permanent_4xx"}
    resp = asyncio.run(client.heartbeat([123], upgrade_status=status))
    assert resp == {"status": "ok"}
    assert captured["payload"]["upgrade_status"] == status
