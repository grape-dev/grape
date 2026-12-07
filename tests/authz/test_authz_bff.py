"""BFF 配置面客户端 · 跨进程到 auth 的读/写冒烟。"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _wait(url: str, proc: subprocess.Popen, tries: int = 100) -> None:
    for _ in range(tries):
        if proc.poll() is not None:
            raise AssertionError("authz exited")
        try:
            with urllib.request.urlopen(url + "/health", timeout=1) as resp:
                if resp.status == 200:
                    return
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.15)
    raise AssertionError("authz not healthy")


def test_bff_reads_and_writes_config(tmp_path, monkeypatch):
    port = _free_port()
    env = dict(os.environ, GRAPE_AUTHZ_DB=str(tmp_path / "authz.sqlite"))
    proc = subprocess.Popen(
        [sys.executable, "apps/authz/main.py", "--port", str(port)],
        cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        _wait(base, proc)
        monkeypatch.setenv("GRAPE_AUTHZ_BASE_URL", base)
        from src.api import authz_bff as bff

        bff.upsert_subject("grape:9")
        bff.grant(subject="grape:9", bundle="repo-writer", scope="org:acme/repo:A")

        bindings = bff.list_bindings(subject_ref="grape:9")
        assert bindings and bindings[0]["bundle_code"] == "repo-writer"

        roles = bff.list_roles()
        writer = next(item for item in roles if item["code"] == "repo-writer")
        assert writer["name_zh"] == "开发者（可推送代码）"

        created = bff.upsert_role("acc-reader", selector={"actions": ["repo.code.read"]})
        assert created["version"] == 1
        assert any(item["code"] == "acc-reader" for item in bff.list_roles())
        assert bff.delete_role("acc-reader")["deleted"] == 1

        assert bff.list_subjects(q="grape:9")

        caps = bff.list_capabilities(domain="repo")
        push = next(item for item in caps if item["code"] == "repo.code.push")
        assert push["name_zh"] == "推送代码"

        assert bff.set_org_default("acme", "none")["ok"] is True
        assert bff.get_org_default("acme")["mode"] == "none"

        assert bff.revoke(subject="grape:9", bundle="repo-writer", scope="org:acme/repo:A")["revoked"] == 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # noqa: PERF203
            proc.kill()