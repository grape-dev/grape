"""Worker cleanup / DevBox 枚举回归（E2E 死信缺陷）。

背景：DevBoxAdapter 没有 list_sandboxes，cleanup job 直接 AttributeError →
job failed → 重试 → dead_letter 反复投递。修复后：
- 适配器缺失 list_sandboxes / 返回 None → 显式 unsupported，job 成功结束；
- DevBoxAdapter 实现 list_sandboxes（SDK 分页），probe 残留可正常清理。
"""
from __future__ import annotations

import asyncio

from src.domains.runtime.engine import cloud_worker as cw


class _AdapterNoList:
    pass


class _AdapterNoneList:
    def list_sandboxes(self, _cfg):
        return None


class _AdapterProbeList:
    def list_sandboxes(self, _cfg):
        return [
            {"sandbox_id": "probe-1", "state": "running",
             "metadata": {"grape_purpose": "probe"}},
            {"sandbox_id": "probe-2", "state": "running",
             "metadata": {"grape_purpose": "task"}},
            {"sandbox_id": "probe-3", "state": "killed",
             "metadata": {"grape_purpose": "probe"}},
        ]

    def kill_sandbox(self, _cfg, sid):
        return sid == "probe-1"


def _run_cleanup(monkeypatch, adapter):
    handlers = cw._WorkerJobHandlers(client=object(), device="worker-a")
    monkeypatch.setattr(cw, "_worker_job_adapter", lambda _pcfg: adapter)
    return asyncio.run(handlers.cleanup({"platform": "devbox"}, payload={}))


def test_cleanup_without_list_sandboxes_is_unsupported_not_dead_letter(monkeypatch):
    out = _run_cleanup(monkeypatch, _AdapterNoList())
    assert out["status"] == "unsupported"
    assert out["killed"] == []
    assert "not implemented" in out["reason"]


def test_cleanup_none_list_is_unsupported_not_raise(monkeypatch):
    out = _run_cleanup(monkeypatch, _AdapterNoneList())
    assert out["status"] == "unsupported" and out["killed"] == []


def test_cleanup_kills_only_probe_sandboxes(monkeypatch):
    out = _run_cleanup(monkeypatch, _AdapterProbeList())
    assert out["killed"] == ["probe-1"]
    assert "status" not in out, "可枚举平台保持既有响应形状（additive 仅在 unsupported 分支）"


def test_devbox_adapter_list_sandboxes_uses_sdk_pagination(monkeypatch):
    import devbox
    from src.domains.runtime.agents.sandbox.backends.devbox import DevBoxAdapter

    calls = []

    class _Page:
        def __init__(self, items, token=None):
            self.items = items
            self.next_token = token

    class _Sandboxes:
        def list(self, **kw):
            calls.append(kw)
            if kw.get("next_token") is None:
                return _Page([{"sandbox_id": "s1", "state": "running",
                               "metadata": {"grape_purpose": "probe"}}], "t2")
            return _Page([{"sandbox_id": "s2", "state": "paused",
                           "metadata": {"grape_purpose": "task"}}], None)

    class _FakeDevBox:
        def __init__(self, **_kw):
            self.sandboxes = _Sandboxes()

    monkeypatch.setattr(devbox, "DevBox", _FakeDevBox)
    out = DevBoxAdapter().list_sandboxes({"api_key": "k", "api_url": "https://x"})
    assert [x["sandbox_id"] for x in out] == ["s1", "s2"]
    assert out[0]["state"] == "running" and out[1]["state"] == "paused"
    assert out[0]["metadata"]["grape_purpose"] == "probe"
    assert len(calls) == 2, "next_token 必须继续翻页"
    assert calls[0]["limit"] == 100