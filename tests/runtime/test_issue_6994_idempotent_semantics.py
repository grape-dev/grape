from __future__ import annotations

import contextlib

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.deps import require_no_session_token
from src.domains.mgmt.routes import settings as settings_routes
from src.domains.runtime.routes import runtime as rt

_API_USER = {"auth_type": "api_key", "id": "1"}


class _Cursor:

    def __init__(self, sink, row):
        self._sink = sink
        self._row = row

    def execute(self, sql, params=()):
        self._sink.append((" ".join(str(sql).split()), params))
        return self

    def fetchone(self):
        return self._row


class _DB:
    def __init__(self, row=None):
        self.sink = []
        self.row = row
        self.committed = False

    def cursor(self):
        return _Cursor(self.sink, self.row)

    def commit(self):
        self.committed = True


def _client(router) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[rt._require_credential] = lambda: 1
    app.dependency_overrides[require_no_session_token] = lambda: _API_USER
    return TestClient(app)



def test_claim_v2_expected_task_mismatch_returns_idle_envelope(monkeypatch):
    monkeypatch.setattr(rt, "_resolve_runtime_by_uid", lambda uid, rid, cred: 7)
    calls = {}

    def _claim(runtime_id, expected_task_id=None, expected_event_seq=None):
        calls["expected"] = (runtime_id, expected_task_id, expected_event_seq)
        return None

    monkeypatch.setattr(rt.service, "claim", _claim)
    fake = _DB(row=(0,))
    monkeypatch.setattr(rt, "db", fake)
    monkeypatch.setattr(rt, "db_lock", contextlib.nullcontext())

    resp = _client(rt.router).post(
        "/api/runtime/runtimes/uid/eng-6994/tasks/claim",
        json={"expected_task_id": "t_expected", "expected_event_seq": 2001})

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"task": None, "scan_request": False}
    assert fake.sink, "未命中后必须复核 pending_skill_scan（结果由夹具行决定，不靠异常吞没）"
    assert calls["expected"] == (7, "t_expected", 2001)



def test_shared_credentials_delete_is_idempotent(monkeypatch):
    fake = _DB(row=None)
    monkeypatch.setattr("src.kernel.session_manager.db", fake)
    monkeypatch.setattr("src.kernel.session_manager.db_lock", contextlib.nullcontext())
    calls = _audit_recorder(monkeypatch)

    resp = _client(settings_routes.router).delete(
        "/api/settings/llm-credentials/repo/missing-cred")

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"message": "已删除", "id": "missing-cred", "deleted": False}
    assert fake.committed is False
    assert fake.sink, "应至少执行一次存在性查询"
    verbs = {sql.split()[0].upper() for sql, _ in fake.sink if sql.split()}
    assert verbs == {"SELECT"}, f"删除不存在凭据只允许读，实际语句 {verbs}"
    assert calls, "幂等命中必须写审计留痕（arch-gate C3-1）"
    _args, _kwargs = calls[0]
    assert _args[0] == "repo_llm_credential_deleted"
    assert _kwargs.get("detail", {}).get("cred_id") == "missing-cred"
    assert _kwargs.get("detail", {}).get("deleted") is False
    assert "api_key" not in str(_kwargs.get("detail"))



@pytest.mark.parametrize("state", ["killed", "lost"])
def test_cloud_sandbox_kill_dead_row_idempotent(monkeypatch, state):
    monkeypatch.setattr(
        rt, "_fetch_across_domains_with_hit",
        lambda sql, params, domains: ([("cubesandbox", state, "", "")], "runtime"))

    def _forbidden(*_a, **_k):
        raise AssertionError("dead sandbox must not reach the platform kill path")

    monkeypatch.setattr(
        "src.domains.runtime.agents.sandbox.backends.default_registry", _forbidden)
    monkeypatch.setattr(rt, "_mark_sandbox_killed_on_domain", _forbidden)
    monkeypatch.setattr(rt, "_write_kill_failed_runtime_only", _forbidden)

    resp = _client(rt.router).delete("/api/runtime/cloud-sandboxes/sbx-6994")

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"status": "already_killed", "state": state}


def test_cloud_sandbox_kill_retry_row_reports_pending(monkeypatch):
    monkeypatch.setattr(
        rt, "_fetch_across_domains_with_hit",
        lambda sql, params, domains: ([("cubesandbox", "kill_failed", "", "")], "runtime"))

    def _forbidden(*_a, **_k):
        raise AssertionError("kill_failed row must not reach the platform kill path")

    monkeypatch.setattr(
        "src.domains.runtime.agents.sandbox.backends.default_registry", _forbidden)
    monkeypatch.setattr(rt, "_mark_sandbox_killed_on_domain", _forbidden)
    monkeypatch.setattr(rt, "_write_kill_failed_runtime_only", _forbidden)

    resp = _client(rt.router).delete("/api/runtime/cloud-sandboxes/sbx-6994")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "kill_pending"
    assert body["state"] == "kill_failed"
    assert "orphan sweep" in body["message"]


def test_cloud_sandbox_kill_stale_row_reaches_platform(monkeypatch):
    monkeypatch.setattr(
        rt, "_fetch_across_domains_with_hit",
        lambda sql, params, domains: ([("cubesandbox", "stale", "", "")], "runtime"))
    seen = {}

    class _Provider:
        def kill_sandbox(self, sandbox_id):
            seen["killed"] = sandbox_id
            return True

    class _Registry:
        def get(self, name):
            return lambda *a, **k: _Provider()

    monkeypatch.setattr(
        "src.domains.runtime.agents.sandbox.backends.default_registry",
        lambda: _Registry())
    monkeypatch.setattr(
        rt, "_mark_sandbox_killed_on_domain", lambda domain, sid, now: 1)

    resp = _client(rt.router).delete("/api/runtime/cloud-sandboxes/sbx-6994")

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"status": "killed"}
    assert seen["killed"] == "sbx-6994"


def test_cloud_sandbox_kill_orphaned_row_not_killable(monkeypatch):
    monkeypatch.setattr(
        rt, "_fetch_across_domains_with_hit",
        lambda sql, params, domains: ([("cubesandbox", "orphaned", "", "")], "runtime"))

    def _forbidden(*_a, **_k):
        raise AssertionError("orphaned sandbox must not reach the platform kill path")

    monkeypatch.setattr(
        "src.domains.runtime.agents.sandbox.backends.default_registry", _forbidden)
    monkeypatch.setattr(rt, "_mark_sandbox_killed_on_domain", _forbidden)
    monkeypatch.setattr(rt, "_write_kill_failed_runtime_only", _forbidden)

    resp = _client(rt.router).delete("/api/runtime/cloud-sandboxes/sbx-6994")

    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == 409
    assert detail["status"] == "not_killable"
    assert detail["state"] == "orphaned"
    assert detail["reconciliation"]


def test_cloud_sandbox_kill_unknown_id_is_explicit_404(monkeypatch):
    monkeypatch.setattr(
        rt, "_fetch_across_domains_with_hit", lambda sql, params, domains: ([], "runtime"))

    resp = _client(rt.router).delete("/api/runtime/cloud-sandboxes/sbx-missing")

    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"]["code"] == 404



def test_undeclared_method_on_claim_still_405():
    c = _client(rt.router)
    assert c.put("/api/runtime/runtimes/1/tasks/claim").status_code == 405


def test_undeclared_method_on_cloud_sandbox_kill_still_405():
    c = _client(rt.router)
    assert c.post("/api/runtime/cloud-sandboxes/sbx-6994").status_code == 405


def test_undeclared_method_on_shared_credential_delete_still_405():
    c = _client(settings_routes.router)
    assert c.post("/api/settings/llm-credentials/repo/missing-cred").status_code == 405


def _audit_recorder(monkeypatch):
    from src.domains.mgmt.auth import audit as _audit
    calls = []
    monkeypatch.setattr(_audit, "log_audit",
                        lambda *a, **k: calls.append((a, k)))
    return calls


def test_shared_credentials_delete_real_row_writes_audit(monkeypatch):
    fake = _DB(row=("gitcode:owner/repo",))
    monkeypatch.setattr("src.kernel.session_manager.db", fake)
    monkeypatch.setattr("src.kernel.session_manager.db_lock", contextlib.nullcontext())
    monkeypatch.setattr(settings_routes, "_require_repo_llm_admin",
                        lambda repo_key, user: None)
    calls = _audit_recorder(monkeypatch)

    resp = _client(settings_routes.router).delete(
        "/api/settings/llm-credentials/repo/cred-c3")

    assert resp.status_code == 200, resp.text
    assert resp.json()["deleted"] is True
    assert fake.committed is True
    assert calls, "实删必须写审计留痕（arch-gate C3-1）"
    args, kwargs = calls[0]
    assert args[0] == "repo_llm_credential_deleted"
    assert kwargs.get("detail", {}).get("deleted") is True
    assert kwargs.get("detail", {}).get("repo_key") == "gitcode:owner/repo"
    assert "api_key" not in str(kwargs.get("detail"))


def _kill_events(caplog):
    import json as _json
    out = []
    for rec in caplog.records:
        msg = rec.getMessage()
        if msg.startswith("sandbox_kill_event: "):
            out.append(_json.loads(msg.split(": ", 1)[1]))
    return out


@pytest.mark.parametrize("state,expected_status", [
    ("killed", "already_killed"),
    ("lost", "already_killed"),
    ("kill_failed", "kill_pending"),
])
def test_cloud_sandbox_kill_idempotent_branches_log_event(
        monkeypatch, caplog, state, expected_status):
    import logging
    caplog.set_level(logging.INFO, logger="devops-bot")
    monkeypatch.setattr(
        rt, "_fetch_across_domains_with_hit",
        lambda sql, params, domains: ([("cubesandbox", state, "", "")], "runtime"))

    def _forbidden(*_a, **_k):
        raise AssertionError("idempotent branch must not reach the platform kill path")

    monkeypatch.setattr(
        "src.domains.runtime.agents.sandbox.backends.default_registry", _forbidden)
    monkeypatch.setattr(rt, "_mark_sandbox_killed_on_domain", _forbidden)
    monkeypatch.setattr(rt, "_write_kill_failed_runtime_only", _forbidden)

    resp = _client(rt.router).delete("/api/runtime/cloud-sandboxes/sbx-6994")

    assert resp.status_code == 200, resp.text
    events = _kill_events(caplog)
    assert len(events) == 1, f"幂等分支应恰一条事件，实际 {events}"
    assert events[0]["status"] == expected_status
    assert events[0]["sandbox_id"] == "sbx-6994"
    assert events[0]["state"] == state
    assert events[0]["actor"] == "1"


def test_cloud_sandbox_kill_orphaned_409_logs_event(monkeypatch, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="devops-bot")
    monkeypatch.setattr(
        rt, "_fetch_across_domains_with_hit",
        lambda sql, params, domains: ([("cubesandbox", "orphaned", "", "")], "runtime"))

    def _forbidden(*_a, **_k):
        raise AssertionError("orphaned sandbox must not reach the platform kill path")

    monkeypatch.setattr(
        "src.domains.runtime.agents.sandbox.backends.default_registry", _forbidden)
    monkeypatch.setattr(rt, "_mark_sandbox_killed_on_domain", _forbidden)
    monkeypatch.setattr(rt, "_write_kill_failed_runtime_only", _forbidden)

    resp = _client(rt.router).delete("/api/runtime/cloud-sandboxes/sbx-6994")

    assert resp.status_code == 409, resp.text
    events = _kill_events(caplog)
    assert len(events) == 1, f"409 拒杀应恰一条事件，实际 {events}"
    assert events[0]["status"] == "not_killable"
    assert events[0]["state"] == "orphaned"


def test_cloud_sandbox_kill_success_logs_event(monkeypatch, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="devops-bot")
    monkeypatch.setattr(
        rt, "_fetch_across_domains_with_hit",
        lambda sql, params, domains: ([("cubesandbox", "stale", "", "")], "runtime"))

    class _Provider:
        def kill_sandbox(self, sandbox_id):
            return True

    class _Registry:
        def get(self, name):
            return lambda *a, **k: _Provider()

    monkeypatch.setattr(
        "src.domains.runtime.agents.sandbox.backends.default_registry",
        lambda: _Registry())
    monkeypatch.setattr(
        rt, "_mark_sandbox_killed_on_domain", lambda domain, sid, now: 1)

    resp = _client(rt.router).delete("/api/runtime/cloud-sandboxes/sbx-6994")

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "killed"
    events = _kill_events(caplog)
    assert len(events) == 1, f"实杀应恰一条事件，实际 {events}"
    assert events[0]["status"] == "killed"
    assert events[0]["provider"] == "cubesandbox"


def test_cloud_sandbox_kill_destroyed_but_writeback_failed_logs_event(
        monkeypatch, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="devops-bot")
    monkeypatch.setattr(
        rt, "_fetch_across_domains_with_hit",
        lambda sql, params, domains: ([("cubesandbox", "stale", "", "")], "runtime"))

    class _Provider:
        def kill_sandbox(self, sandbox_id):
            return True

    class _Registry:
        def get(self, name):
            return lambda *a, **k: _Provider()

    monkeypatch.setattr(
        "src.domains.runtime.agents.sandbox.backends.default_registry",
        lambda: _Registry())
    monkeypatch.setattr(
        rt, "_mark_sandbox_killed_on_domain", lambda domain, sid, now: 0)

    resp = _client(rt.router).delete("/api/runtime/cloud-sandboxes/sbx-6994")

    assert resp.status_code == 500, resp.text
    events = _kill_events(caplog)
    assert len(events) == 1, f"已销毁未回写应恰一条事件，实际 {events}"
    assert events[0]["status"] == "killed_ledger_writeback_failed"
    assert events[0]["provider"] == "cubesandbox"


def test_cloud_sandbox_kill_platform_error_logs_event(monkeypatch, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="devops-bot")
    monkeypatch.setattr(
        rt, "_fetch_across_domains_with_hit",
        lambda sql, params, domains: ([("cubesandbox", "stale", "", "")], "runtime"))

    class _Provider:
        def kill_sandbox(self, sandbox_id):
            raise RuntimeError("provider timeout")

    class _Registry:
        def get(self, name):
            return lambda *a, **k: _Provider()

    monkeypatch.setattr(
        "src.domains.runtime.agents.sandbox.backends.default_registry",
        lambda: _Registry())

    resp = _client(rt.router).delete("/api/runtime/cloud-sandboxes/sbx-6994")

    assert resp.status_code == 500, resp.text
    events = _kill_events(caplog)
    assert len(events) == 1, f"平台抛错应恰一条事件，实际 {events}"
    assert events[0]["status"] == "kill_error"
    assert "provider timeout" in events[0]["error"]
