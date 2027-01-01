"""Unit tests for Issue #6647 upgrade download diagnostics and decoupled status."""
from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
from types import ModuleType

try:
    import aiohttp  # noqa: F401
except ImportError:
    _aiohttp = ModuleType("aiohttp")
    _aiohttp.ClientTimeout = lambda *a, **k: None
    _aiohttp.TCPConnector = lambda *a, **k: None
    _aiohttp.ClientSession = object
    _aiohttp.ClientError = Exception
    sys.modules["aiohttp"] = _aiohttp


def test_sanitize_upgrade_url_strips_query_and_userinfo():
    from src.domains.runtime.engine.agent import _sanitize_upgrade_url

    assert _sanitize_upgrade_url("https://user:secret@example.com:8443/api/runtime/install?token=abc#frag") == (
        "https://example.com:8443/api/runtime/install"
    )
    assert _sanitize_upgrade_url("https://www.grapedev.cn/api/runtime/install") == (
        "https://www.grapedev.cn/api/runtime/install"
    )


def test_perform_upgrade_logs_structured_404_and_keeps_current_version(tmp_path, monkeypatch, caplog):
    from src.domains.runtime.engine import agent as ra

    install_dir = tmp_path / "my worker dir"
    install_dir.mkdir()
    (install_dir / "VERSION").write_text("0.3.4", encoding="utf-8")

    monkeypatch.setattr(ra, "_own_install_dir", lambda: str(install_dir))
    monkeypatch.setattr(ra, "_read_local_worker_version", lambda: "0.3.4")

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[0] == "curl":
            assert "-f" not in cmd
            assert "-w" in cmd
            return subprocess.CompletedProcess(cmd, 0, stdout="404", stderr="")
        raise AssertionError(f"install script must not be executed on 404: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    state = {}
    with caplog.at_level(logging.ERROR, logger="devops-bot"):
        ok = asyncio.run(ra._perform_upgrade(
            "https://www.grapedev.cn?token=secret", "tok", "dev-mac",
            current_version="0.3.4", target_version="0.3.5", attempt=2, upgrade_state=state,
        ))

    assert ok is False
    assert len(calls) == 1
    assert state["state"] == "failed"
    assert state["http_status"] == 404
    assert state["error_class"] == "permanent_4xx"
    msg = caplog.text
    assert "http=404" in msg
    assert "class=permanent_4xx" in msg
    assert "current=0.3.4" in msg
    assert "target=0.3.5" in msg
    assert "attempt=2" in msg
    assert str(install_dir) in msg
    assert "token=secret" not in msg
    assert "keeping current version" in msg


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


def test_perform_upgrade_200_passes_space_install_dir(tmp_path, monkeypatch):
    from src.domains.runtime.engine import agent as ra

    install_dir = tmp_path / "grape worker space"
    install_dir.mkdir()
    (install_dir / "VERSION").write_text("0.3.4", encoding="utf-8")

    monkeypatch.setattr(ra, "_own_install_dir", lambda: str(install_dir))
    monkeypatch.setattr(ra, "_read_local_worker_version", lambda: "0.3.4")

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[0] == "curl":
            return subprocess.CompletedProcess(cmd, 0, stdout="200", stderr="")
        if cmd[0] == "bash":
            assert "--dir" in cmd
            assert cmd[cmd.index("--dir") + 1] == str(install_dir)
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    state = {}
    ok = asyncio.run(ra._perform_upgrade("https://www.grapedev.cn", "tok", upgrade_state=state))
    assert ok is True
    assert len(calls) == 2
    assert state["http_status"] == 200


def test_heartbeat_carries_decoupled_upgrade_status(monkeypatch):
    from src.domains.runtime.engine.client import RuntimeClient

    client = RuntimeClient("https://www.grapedev.cn", "tok")
    captured = {}

    async def fake_request(method, path, payload, **kwargs):
        captured["method"] = method
        captured["path"] = path
        captured["payload"] = payload
        return {"status": "ok"}

    async def fake_hb_session():
        return None

    monkeypatch.setattr(client, "_heartbeat_session", fake_hb_session)
    monkeypatch.setattr(client, "_request", fake_request)
    status = {"state": "backoff", "attempt": 1, "http_status": 404, "error_class": "permanent_4xx"}
    resp = asyncio.run(client.heartbeat([123], upgrade_status=status))
    assert resp == {"status": "ok"}
    assert captured["payload"]["upgrade_status"] == status
