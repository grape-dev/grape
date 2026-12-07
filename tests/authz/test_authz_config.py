"""BFF 配置面路由 · 浏览器侧读/写 + 失败语义。"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _wait(base: str, proc: subprocess.Popen, tries: int = 100) -> None:
    for _ in range(tries):
        if proc.poll() is not None:
            raise AssertionError("authz exited")
        try:
            with urllib.request.urlopen(base + "/health", timeout=1) as resp:
                if resp.status == 200:
                    return
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.15)
    raise AssertionError("authz not healthy")


def _app():
    from src.api import authz_config
    from src.api.deps import get_current_user_or_api_key

    app = FastAPI()
    app.include_router(authz_config.router)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": 9, "auth_type": "jwt", "username": "tester",
    }
    return app


def test_bff_config_routes_end_to_end(tmp_path, monkeypatch):
    port = _free_port()
    env = dict(os.environ, GRAPE_AUTHZ_DB=str(tmp_path / "authz.sqlite"))
    proc = subprocess.Popen([sys.executable, "apps/authz/main.py", "--port", str(port)],
                            cwd=str(ROOT), env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    try:
        _wait(base, proc)
        monkeypatch.setenv("GRAPE_AUTHZ_BASE_URL", base)
        from src.api import authz_bff as bff

        bff.upsert_subject("grape:9")
        bff.upsert_role("acc-reader", selector={"actions": ["repo.code.read"]})
        bff.grant(subject="grape:9", bundle="repo-writer", scope="org:acme/repo:A")

        with TestClient(_app()) as client:
            roles = client.get("/api/authz/roles", params={"org_id": "acme"})
            assert roles.status_code == 200
            writer = next(x for x in roles.json()["items"] if x["code"] == "repo-writer")
            assert writer["name_zh"] == "开发者（可推送代码）"

            caps = client.get("/api/authz/capabilities", params={"domain": "repo"})
            push = next(x for x in caps.json()["items"] if x["code"] == "repo.code.push")
            assert push["name_zh"] == "推送代码"

            bindings = client.get("/api/authz/bindings", params={"subject_ref": "grape:9"})
            assert bindings.json()["items"][0]["bundle_code"] == "repo-writer"

            put = client.put("/api/authz/org-default", json={"org_id": "acme", "mode": "none"})
            assert put.status_code == 200
            got = client.get("/api/authz/org-default", params={"org_id": "acme"})
            assert got.json()["mode"] == "none"

            bad = client.put("/api/authz/org-default", json={"org_id": "acme", "mode": "bogus"})
            assert bad.status_code == 400
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # noqa: PERF203
            proc.kill()


def test_bff_unavailable_maps_503(monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_BASE_URL", "http://127.0.0.1:1")
    with TestClient(_app()) as client:
        res = client.get("/api/authz/capabilities")
        assert res.status_code == 503
        assert res.json()["error_code"] == "AUTHZ_UNAVAILABLE"