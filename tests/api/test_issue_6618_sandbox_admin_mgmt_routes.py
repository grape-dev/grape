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
    from src.api.deps import require_no_session_token_or_admin
    mgmt_app.dependency_overrides[require_no_session_token_or_admin] = lambda: _MOCK_ADMIN
    yield TestClient(mgmt_app)
    mgmt_app.dependency_overrides.clear()
    for attr in ("sandbox_audit", "external_api_audit"):
        if hasattr(mgmt_app.state, attr):
            delattr(mgmt_app.state, attr)


@pytest.fixture
def audit_read_side(monkeypatch, tmp_path):
    from src.domains.runtime.agents.sandbox import bootstrap

    monkeypatch.setattr(bootstrap, "_sandbox_audit", None)
    monkeypatch.setattr(bootstrap, "_external_api_audit", None)
    monkeypatch.setenv(bootstrap.AUDIT_PATH_FACT_DIR_ENV, str(tmp_path / "facts"))
    bootstrap._readonly_audit_logged_path.clear()
    yield bootstrap
    bootstrap._readonly_audit_logged_path.clear()


def _ops(app):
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
        resp = client.get(f"/admin/sandbox/audit/{_TASK_ID}")
        assert resp.headers["content-type"].startswith("application/json"), resp.text
        assert resp.status_code == 503, resp.text
        assert resp.json()["detail"]["reason"] == "path_unpublished", resp.text

    def test_unreachable_audit_log_returns_distinct_503(self, mgmt_app, client,
                                                       audit_read_side, tmp_path):
        audit_read_side._publish_audit_paths({
            audit_read_side.AUDIT_SANDBOX: str(tmp_path / "absent" / "sandbox-audit.jsonl"),
            audit_read_side.AUDIT_EXTERNAL: str(tmp_path / "absent" / "ext.jsonl"),
        })
        resp = client.get(f"/admin/sandbox/external-api-audit/{_TASK_ID}")
        assert resp.status_code == 503, resp.text
        detail = resp.json()["detail"]
        assert detail["reason"] == "log_unreadable", resp.text
        assert detail["path"].endswith("ext.jsonl"), resp.text
