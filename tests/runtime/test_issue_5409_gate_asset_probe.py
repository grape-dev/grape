"""Issue #5409：生成侧仓库门禁资产预探测（VCS contents）回归。"""
from __future__ import annotations

from src.domains.runtime.engine import repogit


class _FakeClient:
    def __init__(self, present=()):
        self.present = set(present)

    def get_file(self, path, ref=""):
        if path in self.present:
            return {"content": "#!/bin/sh\n"}
        return {"error": "HTTP 404", "status_code": 404}


def test_probe_detects_flyway_asset(monkeypatch):
    monkeypatch.setattr(
        "src.domains.runtime.vcs.api_client.create_client",
        lambda *a, **k: _FakeClient({"scripts/check-flyway.sh"}))
    assert repogit.probe_repo_gate_assets("gitcode:VodTeam/VOD-Project") == \
        ["scripts/check-flyway.sh"]


def test_probe_returns_none_when_all_candidates_error(monkeypatch):
    class _Broken:
        def get_file(self, path, ref=""):
            return {"error": "network_error"}

    monkeypatch.setattr(
        "src.domains.runtime.vcs.api_client.create_client",
        lambda *a, **k: _Broken())
    assert repogit.probe_repo_gate_assets("gitcode:owner/repo") is None
