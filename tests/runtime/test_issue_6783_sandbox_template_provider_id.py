from __future__ import annotations

import contextlib

from src.domains.mgmt import public as mgmt_public
from src.domains.runtime.agents.sandbox import backends
from src.domains.runtime.agents.sandbox.repository import SandboxRepository


def test_query_sandbox_template_returns_platform_not_provider_id(monkeypatch):
    resolved: list[str] = []

    class _Adapter:
        priority = 10

    class _DB:
        def cursor(self):
            return None

    monkeypatch.setattr(backends, "get_cloud_platforms", lambda: ["cubesandbox"])
    monkeypatch.setattr(backends, "get_adapter", lambda _p: _Adapter())
    monkeypatch.setattr(
        mgmt_public, "sandbox_template_candidates",
        lambda _like: [("tpl-1", "pid-abc", '["hermes"]', "2026-01-01")])

    def _platform(provider_id: str) -> str:
        resolved.append(provider_id)
        return "cubesandbox" if provider_id == "pid-abc" else ""

    monkeypatch.setattr(mgmt_public, "sandbox_provider_platform", _platform)

    repo = SandboxRepository(session_factory=lambda: (_DB(), contextlib.nullcontext()))
    template_id, platform = repo.query_sandbox_template("hermes", 1)

    assert template_id == "tpl-1"
    assert platform == "cubesandbox"
    assert platform != "pid-abc"
    assert resolved == ["pid-abc"]
