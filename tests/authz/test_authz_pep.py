"""PEP 客户端：三档语义 + 跨进程到 PDP 的端到端。"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from src.api import authz_pep

ROOT = Path(__file__).resolve().parents[2]


def test_off_does_not_call(monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "off")

    def boom(**kwargs):
        raise AssertionError("off 模式不得调 PDP")

    monkeypatch.setattr(authz_pep, "check", boom)
    ok, res = authz_pep.authorize(subject="grape:9", capability="repo.code.read",
                                  scope="org:acme/repo:A")
    assert ok is True
    assert res["mode"] == "off"


def test_shadow_allows_but_logs(monkeypatch, caplog):
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "shadow")
    monkeypatch.setattr(authz_pep, "check", lambda **kw: {"allow": False, "reason": "TIER_INSUFFICIENT"})
    with caplog.at_level("WARNING"):
        ok, res = authz_pep.authorize(subject="grape:9", capability="repo.code.read",
                                      scope="org:acme/repo:A")
    assert ok is True
    assert res["reason"] == "TIER_INSUFFICIENT"
    assert "[AUTHZ] shadow deny" in caplog.text


def test_enforce_denies(monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "enforce")
    monkeypatch.setattr(authz_pep, "check", lambda **kw: {"allow": False, "reason": "EXPLICIT_DENY"})
    ok, res = authz_pep.authorize(subject="grape:9", capability="repo.code.read",
                                  scope="org:acme/repo:A")
    assert ok is False
    assert res["mode"] == "enforce"


def test_unavailable_fails_closed(monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "enforce")

    def down(**kwargs):
        raise authz_pep.AuthzUnavailable("connection refused")

    monkeypatch.setattr(authz_pep, "check", down)
    with pytest.raises(authz_pep.AuthzUnavailable):
        authz_pep.authorize(subject="grape:9", capability="repo.code.read",
                            scope="org:acme/repo:A")


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _request(method: str, url: str, payload: dict) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method=method,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode())


def _post(url: str, payload: dict) -> dict:
    return _request("POST", url, payload)


def _put(url: str, payload: dict) -> dict:
    return _request("PUT", url, payload)


def _wait_health(url: str, proc: subprocess.Popen, tries: int = 100) -> None:
    last = ""
    for _ in range(tries):
        if proc.poll() is not None:
            raise AssertionError(f"authz exited: {proc.stderr.read() if proc.stderr else ''}")
        try:
            with urllib.request.urlopen(url + "/health", timeout=1) as resp:
                if resp.status == 200:
                    return
        except Exception as exc:  # noqa: BLE001
            last = str(exc)
        time.sleep(0.15)
    raise AssertionError(f"authz not healthy: {last}")


@pytest.mark.timeout(60)
def test_pep_to_pdp_cross_process(tmp_path, monkeypatch):
    port = _free_port()
    env = dict(os.environ, GRAPE_AUTHZ_DB=str(tmp_path / "authz.sqlite"))
    proc = subprocess.Popen(
        [sys.executable, "apps/authz/main.py", "--port", str(port)],
        cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        _wait_health(base, proc)
        _post(base + "/v1/subjects/upsert", {"external_ref": "grape:9", "kind": "human"})
        _put(base + "/v1/roles/org-member", {
            "code": "org-member", "selector": {"actions": ["org.member.read"]},
        })
        _post(base + "/v1/bindings", {
            "op": "grant", "subject": "grape:9", "bundle": "org-member", "scope": "org:acme",
        })
        _post(base + "/v1/bindings", {
            "op": "grant", "subject": "grape:9", "bundle": "repo-writer", "scope": "org:acme/repo:A",
        })

        monkeypatch.setenv("GRAPE_AUTHZ_MODE", "enforce")
        monkeypatch.setenv("GRAPE_AUTHZ_BASE_URL", base)
        ok, res = authz_pep.authorize(subject="grape:9", capability="repo.code.read",
                                      scope="org:acme/repo:A")
        assert ok is True
        assert res["reason"] == "ALLOW"
        assert res["mode"] == "enforce"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # noqa: PERF203
            proc.kill()