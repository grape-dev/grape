from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import src.domains.mgmt.routes.settings as settings_routes


class _Transport:
    def __init__(self):
        self.calls = 0

    def scan(self):
        self.calls += 1
        return None


class _Adapter:

    platform = "fakecap"
    MANIFEST = {
        "platform": "fakecap",
        "display_name": "FakeCap",
        "capabilities": ["create", "kill", "exec", "list_templates"],
        "config_schema": None,
        "sdk": {"package": "fake", "lazy": True},
        "priority": 100,
        "min_worker_version": "",
    }

    def __init__(self):
        self.transport = _Transport()

    def list_templates(self, config):
        return self.transport.scan()


class _Cursor:
    def execute(self, *_args, **_kwargs):
        return None

    def fetchone(self):
        return ("fakecap", 1)


class _DB:
    def cursor(self):
        return _Cursor()


class _RepeatableLock:

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


_SNAPSHOTS = {
    "capability_mismatch": {
        "executor_count": 1,
        "executor_state": "capability_mismatch",
        "executor_platform": "fakeless",
        "executor_last_seen": "",
        "executor_worker_name": "",
        "executor_bound_count": 1,
        "connection_status": "unknown",
        "connection_checked_at": "",
        "connection_source": "worker",
    },
    "available": {
        "executor_count": 1,
        "executor_state": "available",
        "executor_platform": "fakecap",
        "executor_last_seen": "",
        "executor_worker_name": "worker-1",
        "executor_bound_count": 1,
        "connection_status": "unknown",
        "connection_checked_at": "",
        "connection_source": "worker",
    },
}


def _patch_common(monkeypatch, adapter, executor_state):
    from src.kernel import session_manager
    from src.domains.mgmt.admin import executor_precheck

    monkeypatch.setattr(session_manager, "db", _DB())
    monkeypatch.setattr(session_manager, "db_lock", _RepeatableLock())
    monkeypatch.setattr(settings_routes, "_sb_cred_report_owner", lambda *_a, **_k: True)
    monkeypatch.setattr(
        settings_routes, "_provider_config_from_db",
        lambda *_a, **_k: {"api_url": "http://fake.invalid", "endpoint": "http://fake.invalid"})

    snap = dict(_SNAPSHOTS[executor_state])
    monkeypatch.setattr(
        executor_precheck, "provider_executor_snapshots",
        lambda provider_ids: {str(p): dict(snap) for p in (provider_ids or [])})

    import src.domains.runtime.public as runtime_public
    monkeypatch.setattr(runtime_public, "get_adapter", lambda _platform: adapter)


def test_missing_capability_endpoint_4xx_and_zero_platform_calls(monkeypatch):
    from fastapi import HTTPException
    from src.domains.mgmt import public as mgmt_public

    adapter = _Adapter()
    _patch_common(monkeypatch, adapter, "capability_mismatch")
    enqueued: list = []
    monkeypatch.setattr(mgmt_public, "run_sandbox_worker_job",
                        lambda *a, **k: enqueued.append((a, k)))

    with pytest.raises(HTTPException) as ei:
        settings_routes.scan_sandbox_templates("provider-1", user={})

    assert ei.value.status_code == 409
    detail = ei.value.detail if isinstance(ei.value.detail, dict) else {}
    assert detail.get("error_code") == "NO_MATCHING_CAPABILITY"
    assert detail.get("executor_state") == "capability_mismatch"
    assert enqueued == [], "能力不匹配时仍入了 scan 作业"
    assert adapter.transport.calls == 0, "能力缺失时仍发出了平台请求"


def test_capable_endpoint_enqueues_worker_pull_job(monkeypatch):
    from src.domains.mgmt import public as mgmt_public

    adapter = _Adapter()
    _patch_common(monkeypatch, adapter, "available")
    calls: list = []

    def _fake_job(provider_id, job_type, **kwargs):
        calls.append((provider_id, job_type, kwargs))
        return {"ok": True, "job_id": "job-1",
                "result": {"scanned": 2, "valid": 2, "updated": 0, "added": 1}}

    monkeypatch.setattr(mgmt_public, "run_sandbox_worker_job", _fake_job)

    out = settings_routes.scan_sandbox_templates("provider-1", user={"username": "u"})

    assert calls and calls[0][1] == "scan", "能力具备时未入队 scan 作业"
    assert out["scanned"] == 2 and out["added"] == 1
    assert out["worker_job_id"] == "job-1"
    assert out["executor"] == "worker"
    assert adapter.transport.calls == 0, "控制面不得直连平台（Worker pull only）"


def test_capability_gate_precedes_worker_job_enqueue():
    import inspect

    from src.domains.mgmt import job_submission

    submit_src = inspect.getsource(job_submission.JobSubmissionService.submit)
    gate = submit_src.find("self._guard(")
    enqueue = submit_src.find("self._enqueue(")
    assert gate != -1, "统一提交流程缺少执行器/能力前置判定"
    assert enqueue != -1, "统一提交流程未入队 Worker 作业"
    assert gate < enqueue, "能力判定晚于作业入队（点击后才 409 的回潮）"

    src = inspect.getsource(settings_routes.scan_sandbox_templates)
    assert "submit_worker_job" in src, "扫描端点未走统一 Worker job 提交流程"
    assert "get_adapter(" not in src, "控制面残留 adapter 直连"
    assert ".list_templates(" not in src, "控制面残留平台列表直连"
