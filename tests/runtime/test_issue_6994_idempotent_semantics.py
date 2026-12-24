"""Issue #6994：三处「目标不存在/已终态」操作的幂等语义（HTTP 级）。

三处同签名缺陷：对「不存在/已终态」目标的合法操作实际回 405，调用方把它误判成
「方法不支持」。本套件走完整路由（方法约束 + 鉴权依赖 + 处理函数），断言同一路径
对已声明方法返回 200 幂等信封，未声明方法仍在进处理函数前 405。
"""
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
    """按需回一行结果的游标；语句与其参数全部记账，供写操作白名单断言。"""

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
    """最小应用：只挂被测 router，鉴权依赖换成夹具身份。"""
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[rt._require_credential] = lambda: 1
    app.dependency_overrides[require_no_session_token] = lambda: _API_USER
    return TestClient(app)


# ---------------------------------------------------------------------------
# 定向 claim 未命中 → 200 空任务信封
# ---------------------------------------------------------------------------

def test_claim_v2_expected_task_mismatch_returns_idle_envelope(monkeypatch):
    """expected 身份不匹配 → 空任务信封，绝不回退领其它任务。"""
    monkeypatch.setattr(rt, "_resolve_runtime_by_uid", lambda uid, rid, cred: 7)
    calls = {}

    def _claim(runtime_id, expected_task_id=None, expected_event_seq=None):
        calls["expected"] = (runtime_id, expected_task_id, expected_event_seq)
        return None  # 定向未命中：服务层无任务

    monkeypatch.setattr(rt.service, "claim", _claim)
    # claim 路由内联查询 pending_skill_scan（不走 _pending_scan_request）：
    # 打桩 db 让该查询确定返回「无扫描请求」，断言不依赖 DB 异常被 except 吞掉。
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


# ---------------------------------------------------------------------------
# 删除不存在的仓库共享凭据 → 200 幂等，不新建记录
# ---------------------------------------------------------------------------

def test_shared_credentials_delete_is_idempotent(monkeypatch):
    """凭据不存在时删除仍回 200，业务面只读不写（审计留痕走 log_audit 通道，
    arch-gate C3-1 整改后审计写入经同一进程库连接，故此处钉死记录器隔离业务断言）。"""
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


# ---------------------------------------------------------------------------
# 强杀 sandbox → 按台账状态区分 200 幂等 / 走平台 / 409 不可杀
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("state", ["killed", "lost"])
def test_cloud_sandbox_kill_dead_row_idempotent(monkeypatch, state):
    """killed/lost（确定死亡）命中直接 200 already_killed，
    platform kill 与台账回写都不得发生。"""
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
    """kill_failed（平台箱可能仍活）不得与确定死亡同状态：回 200 kill_pending 并
    保留行台账状态；重试归孤儿清扫，路由不重复调平台。"""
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
    """stale 是被同 task 新箱取代的历史行，平台旧箱可能仍存活 → 必须走平台 kill。"""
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
    """orphaned 凭据已吊销、provider_id 清零 → 409 可区分语义并附对账依据，
    不伪「已杀」、不调平台。"""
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
    """从未存在的 id 与已终态刻意区分：回 404 而不是 405 或伪「已杀」。"""
    monkeypatch.setattr(
        rt, "_fetch_across_domains_with_hit", lambda sql, params, domains: ([], "runtime"))

    resp = _client(rt.router).delete("/api/runtime/cloud-sandboxes/sbx-missing")

    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"]["code"] == 404


# ---------------------------------------------------------------------------
# 未声明的 HTTP 方法仍 405（幂等化不得放宽方法约束）
# ---------------------------------------------------------------------------

def test_undeclared_method_on_claim_still_405():
    c = _client(rt.router)
    # claim 路径只声明 POST；PUT 属未声明方法，必须在进处理函数前 405。
    assert c.put("/api/runtime/runtimes/1/tasks/claim").status_code == 405


def test_undeclared_method_on_cloud_sandbox_kill_still_405():
    c = _client(rt.router)
    # kill 路径只声明 DELETE；POST 不得被幂等化吸收。
    assert c.post("/api/runtime/cloud-sandboxes/sbx-6994").status_code == 405


def test_undeclared_method_on_shared_credential_delete_still_405():
    c = _client(settings_routes.router)
    # 共享凭据删除只声明 DELETE；POST 该路径必须 405。
    assert c.post("/api/settings/llm-credentials/repo/missing-cred").status_code == 405

# ---------------------------------------------------------------------------
# arch-gate C3-1（2026-12-16）：破坏性终态操作的审计/事件留痕
# 审计断言走 monkeypatch 记录器（同 test_llm_credential_user_toggle 口径）；
# kill 侧结构化事件用 caplog 按 "sandbox_kill_event:" 前缀捕获。
# ---------------------------------------------------------------------------

def _audit_recorder(monkeypatch):
    from src.domains.mgmt.auth import audit as _audit
    calls = []
    monkeypatch.setattr(_audit, "log_audit",
                        lambda *a, **k: calls.append((a, k)))
    return calls


def test_shared_credentials_delete_real_row_writes_audit(monkeypatch):
    """实删分支必须写审计：deleted=True + repo_key 归属可追责。"""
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
    """幂等分支（already_killed / kill_pending）原先零日志，必须各落一条结构化事件。"""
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
    """orphaned 409 拒杀也必须留痕（凭据吊销后的手动清理对账依据）。"""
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
    """平台实杀成功路径必须落 killed 事件（provider 归因）。"""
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
    """平台已销毁、台账回写失败（500）也必须留痕：破坏性动作已发生。"""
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
    """平台 kill 抛错（箱是否销毁未知）也必须留痕，供按 sandbox_id 对账。"""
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
