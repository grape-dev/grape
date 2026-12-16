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
    """凭据不存在时删除仍回 200，且只读不写。"""
    fake = _DB(row=None)
    monkeypatch.setattr("src.kernel.session_manager.db", fake)
    monkeypatch.setattr("src.kernel.session_manager.db_lock", contextlib.nullcontext())

    resp = _client(settings_routes.router).delete(
        "/api/settings/llm-credentials/repo/missing-cred")

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"message": "已删除", "id": "missing-cred", "deleted": False}
    assert fake.committed is False
    assert fake.sink, "应至少执行一次存在性查询"
    verbs = {sql.split()[0].upper() for sql, _ in fake.sink if sql.split()}
    assert verbs == {"SELECT"}, f"删除不存在凭据只允许读，实际语句 {verbs}"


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