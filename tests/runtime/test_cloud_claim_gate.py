"""云沙箱 claim 门：不可执行任务不消费；local worker 完全不受影响。

用户裁定（2026-12-23）：
- 只有 runtime_type='cloud' 受此门约束；
- provider 不可用 / 容量满 / 无可用 LLM → 任务保持 queued（不 claim、attempts 不变）。
"""
import pytest

from src.domains.runtime.engine import claim_cloud_gate as g


class FakeCursor:
    def __init__(self, runtime_row=None, count=0):
        self.runtime_row = runtime_row
        self.count = count
        self.last = None

    def execute(self, sql, args=()):
        self.last = (sql, args)
        if "FROM agent_runtimes" in sql:
            return self
        if "COUNT(*)" in sql:
            return self
        return self

    def fetchone(self):
        sql = (self.last or ("",))[0]
        if "FROM agent_runtimes" in sql:
            return self.runtime_row
        if "COUNT(*)" in sql:
            return (self.count,)
        return None


def test_local_runtime_returns_none():
    c = FakeCursor(runtime_row=("local", None, "hermes", None))
    assert g.cloud_claim_snapshot(c, 1) is None


def test_local_skip_reason_always_empty():
    assert g.cloud_skip_reason(None, {"id": "t1"}) == ""


def test_cloud_provider_missing_is_skipped():
    snap = {"provider_ok": False, "provider_id": "p-missing"}
    assert g.cloud_skip_reason(snap, {"id": "t1"}) == g.SKIP_PROVIDER


def test_cloud_capacity_full_is_skipped():
    snap = {"provider_ok": True, "max_sandboxes": 2, "active": 2, "engine_type": "hermes"}
    assert g.cloud_skip_reason(snap, {"id": "t1"}) == g.SKIP_CAPACITY


def test_cloud_llm_missing_is_skipped(monkeypatch):
    import src.domains.runtime.agents.llm_availability as av
    monkeypatch.setattr(av, "llm_available_for_task",
                        lambda *a, **k: (False, "no_system_credential", ""))
    snap = {"provider_ok": True, "max_sandboxes": 0, "active": 0,
            "engine_type": "hermes", "mode": "system", "cache": {}}
    assert g.cloud_skip_reason(snap, {"id": "t1", "user_id": "u1", "repo_key": "r"}) == g.SKIP_LLM


def test_cloud_llm_available_is_allowed(monkeypatch):
    import src.domains.runtime.agents.llm_availability as av
    monkeypatch.setattr(av, "llm_available_for_task", lambda *a, **k: (True, "", "system"))
    snap = {"provider_ok": True, "max_sandboxes": 0, "active": 0,
            "engine_type": "hermes", "mode": "system", "cache": {}}
    assert g.cloud_skip_reason(snap, {"id": "t1"}) == ""
