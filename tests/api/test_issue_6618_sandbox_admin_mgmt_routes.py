"""Issue #6618：4 进程 mgmt 装配下沙箱审计/告警路由的可见性与错误形态。

回归三层：
1. `src/api/grape_server.py`（A 进程）的装配清单漏挂 `sandbox_admin`，同域 SPA 的
   `/admin/{path:path}` 兜底把 `/admin/sandbox/audit/*` 吞成 admin.html（HTML 404）；
2. 审计实例只存在于 `sandbox/bootstrap.py` 模块级单例，`app.state.sandbox_audit`
   全仓无赋值点——只补挂 router 仍恒 503；
3. 只读查询按写侧发布的路径事实取文件：事实重发（写入方换路径）后仍读旧路径，旧文件
   在就继续返回旧记录，新任务静默成 `total=0`。

因此用例同时钉住「路由先于 SPA 注册」「无 app.state 时按只读访问器取实例」与
「每次查询按最新事实取路径」，只补挂不修实例、只修实例不挂路由、或按首次解析结果
缓存路径，都会被其中一条判红。
"""
from __future__ import annotations

import importlib
import json
import os

import pytest
from fastapi.testclient import TestClient

_MOCK_ADMIN = {"id": 1, "username": "admin", "is_admin": 1}
_AUDIT_PATH = "/admin/sandbox/audit/{task_id}"
_ALERTS_PATH = "/admin/sandbox/audit/{task_id}/alerts"
_SPA_ADMIN_PATH = "/admin/{path:path}"
_TASK_ID = "t_69fa5d67a16a"


@pytest.fixture(scope="module")
def mgmt_app():
    os.environ.setdefault("GRAPE_AUTO_DETECT_URL", "false")
    return importlib.import_module("src.api.grape_server").app


@pytest.fixture
def client(mgmt_app):
    """请求级客户端（不进 lifespan）：本回归只关心路由装配与实例取用。"""
    from src.api.deps import require_no_session_token_or_admin
    mgmt_app.dependency_overrides[require_no_session_token_or_admin] = lambda: _MOCK_ADMIN
    yield TestClient(mgmt_app)
    mgmt_app.dependency_overrides.clear()
    for attr in ("sandbox_audit", "external_api_audit"):
        if hasattr(mgmt_app.state, attr):
            delattr(mgmt_app.state, attr)


@pytest.fixture
def audit_read_side(monkeypatch, tmp_path):
    """把读侧钉在跨进程路径上：摘掉同进程写入方单例、隔离事实目录。"""
    from src.domains.runtime.agents.sandbox import bootstrap

    monkeypatch.setattr(bootstrap, "_sandbox_audit", None)
    monkeypatch.setattr(bootstrap, "_external_api_audit", None)
    monkeypatch.setenv(bootstrap.AUDIT_PATH_FACT_DIR_ENV, str(tmp_path / "facts"))
    bootstrap._readonly_audit_logged_path.clear()
    yield bootstrap
    bootstrap._readonly_audit_logged_path.clear()


def _ops(app):
    """展开 app.routes（含 `_IncludedRouter` 惰性包装）为 (注册序, METHOD, path)。"""
    from src.api.openapi import _iter_routes
    out = []
    for idx, route in enumerate(app.routes):
        for r in _iter_routes(route):
            for method in (getattr(r, "methods", None) or set()):
                out.append((idx, str(method).upper(), getattr(r, "path", None)))
    return out


class TestMgmtRouteAssembly:
    def test_audit_routes_registered_before_spa(self, mgmt_app):
        ops = _ops(mgmt_app)
        spa = [idx for idx, _m, path in ops if path == _SPA_ADMIN_PATH]
        assert spa, "SPA 兜底 /admin/{path:path} 应存在——它是遮蔽源，也是本用例的对照基准"
        for path in (_AUDIT_PATH, _ALERTS_PATH):
            idx = [i for i, m, p in ops if p == path and m == "GET"]
            assert idx, f"{path} 未在 mgmt app 注册（装配清单漏挂 sandbox_admin）"
            assert idx[0] < spa[0], (
                f"{path} 注册在后（{idx[0]}）而 SPA 兜底在前（{spa[0]}）——请求会被 admin.html 吞掉")


class TestAuditQueryJson:
    """端点返回 JSON：漏挂时这里是 SPA 的 HTML 200/404，content-type 断言即判红。"""

    def test_audit_from_state_returns_json(self, mgmt_app, client):
        class _Audit:
            def get_events_by_task(self, task_id):
                return []

        mgmt_app.state.sandbox_audit = _Audit()
        resp = client.get(f"/admin/sandbox/audit/{_TASK_ID}")
        assert resp.headers["content-type"].startswith("application/json"), resp.text
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"total": 0, "events": [], "has_more": False}

    def test_alerts_from_state_returns_json(self, mgmt_app, client):
        class _Audit:
            def get_events_by_task(self, task_id):
                return []

        mgmt_app.state.sandbox_audit = _Audit()
        resp = client.get(f"/admin/sandbox/audit/{_TASK_ID}/alerts")
        assert resp.headers["content-type"].startswith("application/json"), resp.text
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"total": 0, "alerts": [], "has_more": False}

    def test_invalid_task_id_returns_json_400(self, mgmt_app, client):
        resp = client.get("/admin/sandbox/audit/bad!id")
        assert resp.headers["content-type"].startswith("application/json"), resp.text
        assert resp.status_code == 400, resp.text

    def test_reader_fallback_without_init_returns_empty(self, mgmt_app, client,
                                                       audit_read_side, tmp_path):
        """无 app.state 时按只读查询取记录：写侧发布路径但尚无事件 → 空集，且读侧不写盘。"""
        audit_file = tmp_path / "sandbox-audit.jsonl"
        audit_read_side._publish_audit_paths({
            audit_read_side.AUDIT_SANDBOX: str(audit_file),
            audit_read_side.AUDIT_EXTERNAL: str(audit_file),
        })
        resp = client.get(f"/admin/sandbox/audit/{_TASK_ID}")
        assert resp.status_code == 200, resp.text
        assert resp.json()["total"] == 0
        assert not audit_file.exists(), "只读查询建了审计文件——读侧写盘"
        assert not (tmp_path / "sandbox-audit.jsonl.hmac").exists(), (
            "只读查询生成了 HMAC 密钥——会让写入方的哈希链断链")

    def test_reader_sees_events_written_by_write_side(self, mgmt_app, client,
                                                     audit_read_side, tmp_path):
        """读写同源：写侧 FileAuditLogger 落盘的事件经 mgmt 只读查询原样可见。"""
        from src.domains.runtime.agents.common.audit import AuditEvent, AuditKind
        from src.domains.runtime.agents.sandbox.audit import FileAuditLogger

        audit_file = tmp_path / "sandbox-audit.jsonl"
        audit_read_side._publish_audit_paths({
            audit_read_side.AUDIT_SANDBOX: str(audit_file),
            audit_read_side.AUDIT_EXTERNAL: str(audit_file),
        })
        writer = FileAuditLogger(str(audit_file))
        writer.log(AuditEvent(ts="2026-01-01T00:00:01Z", task_id=_TASK_ID,
                              kind=AuditKind.SANDBOX_ACCESS, outcome="allow",
                              host="example.com", method="GET", path="/x"))
        writer._writer.flush()
        assert writer.get_events_by_task(_TASK_ID), "写侧未落盘，同源断言无从谈起"

        resp = client.get(f"/admin/sandbox/audit/{_TASK_ID}")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["total"] == 1, body
        assert body["events"][0]["host"] == "example.com"

    def test_reader_follows_republished_audit_path(self, mgmt_app, client,
                                                  audit_read_side, tmp_path):
        """写侧重发路径事实后，下一次查询必须读新路径指向的文件。

        写入方重启可能落到另一条路径（可写性 fallback 变化）。读侧若把首次解析结果
        留在进程里，旧文件在就继续读旧文件——新任务的记录静默为 total=0，与「该任务
        无事件」再次同形。
        """
        from src.domains.runtime.agents.common.audit import AuditEvent, AuditKind
        from src.domains.runtime.agents.sandbox.audit import FileAuditLogger

        old_file = tmp_path / "old" / "sandbox-audit.jsonl"
        new_file = tmp_path / "new" / "sandbox-audit.jsonl"
        old_file.parent.mkdir()
        new_file.parent.mkdir()
        writer = FileAuditLogger(str(old_file))
        writer.log(AuditEvent(ts="2026-01-01T00:00:01Z", task_id=_TASK_ID,
                              kind=AuditKind.SANDBOX_ACCESS, outcome="allow",
                              host="old-host", method="GET", path="/x"))
        writer._writer.flush()
        audit_read_side._publish_audit_paths({
            audit_read_side.AUDIT_SANDBOX: str(old_file),
            audit_read_side.AUDIT_EXTERNAL: str(old_file),
        })
        assert client.get(f"/admin/sandbox/audit/{_TASK_ID}").json()["total"] == 1

        audit_read_side._publish_audit_paths({
            audit_read_side.AUDIT_SANDBOX: str(new_file),
            audit_read_side.AUDIT_EXTERNAL: str(new_file),
        })
        resp = client.get(f"/admin/sandbox/audit/{_TASK_ID}")
        assert resp.status_code == 200, resp.text
        assert resp.json()["total"] == 0, (
            "读侧仍按上一条事实取事件——写入方换路径后读到的是另一份文件")

    def test_unpublished_audit_path_returns_distinct_503(self, mgmt_app, client,
                                                        audit_read_side):
        """写侧没发布路径事实（两侧不在同一文件系统）→ 503 path_unpublished，而非 total=0。"""
        resp = client.get(f"/admin/sandbox/audit/{_TASK_ID}")
        assert resp.headers["content-type"].startswith("application/json"), resp.text
        assert resp.status_code == 503, resp.text
        assert resp.json()["detail"]["reason"] == "path_unpublished", resp.text

    def test_unreachable_audit_log_returns_distinct_503(self, mgmt_app, client,
                                                       audit_read_side, tmp_path):
        """事实指向本进程看不到的目录 → 503 log_unreadable，而非「该任务无审计事件」。"""
        audit_read_side._publish_audit_paths({
            audit_read_side.AUDIT_SANDBOX: str(tmp_path / "absent" / "sandbox-audit.jsonl"),
            audit_read_side.AUDIT_EXTERNAL: str(tmp_path / "absent" / "ext.jsonl"),
        })
        resp = client.get(f"/admin/sandbox/external-api-audit/{_TASK_ID}")
        assert resp.status_code == 503, resp.text
        detail = resp.json()["detail"]
        assert detail["reason"] == "log_unreadable", resp.text
        assert detail["path"].endswith("ext.jsonl"), resp.text