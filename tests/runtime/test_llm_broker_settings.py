from __future__ import annotations

import sqlite3
import threading

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.domains.runtime import llm_broker_settings as s


@pytest.fixture(autouse=True)
def _ready_node(monkeypatch):
    import src.domains.runtime.llm_broker_nodes as nodes
    monkeypatch.setattr(nodes, "has_ready_node", lambda: True)


@pytest.fixture()
def memdb(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    import src.kernel.session_manager as sm

    monkeypatch.setattr(sm, "db", conn, raising=False)
    monkeypatch.setattr(sm, "db_lock", threading.Lock(), raising=False)
    s.invalidate_cache()
    yield conn
    s.invalidate_cache()


def test_ensure_seeds_off_default(memdb):
    assert s.ensure_table() is True
    cur = s.get_settings(force=True)
    assert cur["mode"] == "off" and cur["broker_url"] == ""
    mode, target, reason = s.resolve_target("https://main.example.com")
    assert (mode, target, reason) == ("off", "", "off")


def test_switch_to_external_takes_effect(memdb):
    s.ensure_table()
    out = s.update_settings("external", "https://main.example.com/llm-gw", "admin")
    assert out["mode"] == "external" and out["version"] == 2
    mode, target, reason = s.resolve_target("http://broker.example.test:8090")
    assert mode == "external" and target == "http://broker.example.test:8090/llm-gw" and reason == ""
    mode, target, reason = s.resolve_target("http://127.0.0.1:8090/")
    assert target == "http://127.0.0.1:8090/llm-gw", "尾斜杠要归一"
    mode, target, reason = s.resolve_target("")
    assert target == "https://main.example.com/llm-gw" and reason == ""


def test_external_requires_url(memdb):
    s.ensure_table()
    with pytest.raises(ValueError):
        s.update_settings("external", "", "admin")
    with pytest.raises(ValueError):
        s.update_settings("external", "ftp://x", "admin")
    with pytest.raises(ValueError):
        s.update_settings("bogus", "", "admin")


def test_external_refuses_signing_without_confirmed_node(memdb, monkeypatch):
    import src.domains.runtime.llm_broker_nodes as nodes
    s.ensure_table()
    s.update_settings("external", "https://main.example.com", "admin")
    monkeypatch.setattr(nodes, "has_ready_node", lambda: False)
    mode, target, reason = s.resolve_target("https://main.example.com")
    assert mode == "external" and target == "" and reason == "external_node_unconfirmed"


def test_off_mode_refuses(memdb):
    s.ensure_table()
    s.update_settings("off", "", "admin")
    mode, target, reason = s.resolve_target("https://main.example.com")
    assert reason == "off"


def test_missing_row_is_fail_closed(memdb):
    s.ensure_table()
    memdb.execute(f"DELETE FROM {s.TABLE}")
    memdb.commit()
    s.invalidate_cache()
    cur = s.get_settings(force=True)
    assert cur["mode"] == "off", "空表应自动补种默认行（P1 seed=off），而不是拒签全站"

    s.invalidate_cache()
    s._seed_attempted = True
    memdb.execute(f"DELETE FROM {s.TABLE}")
    memdb.commit()
    s.invalidate_cache()
    cur = s.get_settings(force=True)
    assert cur.get("missing_row") is True
    mode, target, reason = s.resolve_target("https://main.example.com")
    assert reason == "missing_row", "行缺失必须 fail-closed"


def test_missing_table_falls_back_to_env(memdb, monkeypatch):
    monkeypatch.setenv("GRAPE_LLM_BROKER_MODE", "embedded")
    s.invalidate_cache()
    cur = s.get_settings(force=True)
    assert cur.get("missing_table") is True
    mode, target, reason = s.resolve_target("https://main.example.com")
    assert mode == "embedded" and target == "https://main.example.com" and reason == ""


def test_cache_is_used_until_invalidated(memdb):
    s.ensure_table()
    s.get_settings(force=True)
    memdb.execute(f"UPDATE {s.TABLE} SET mode='embedded' WHERE id=?", (s.ROW_ID,))
    memdb.commit()
    assert s.get_settings()["mode"] == "off"
    assert s.get_settings(force=True)["mode"] == "embedded"



def _admin_app():
    from src.api.deps import require_admin
    from src.domains.mgmt.routes import llm_broker_admin as api

    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[require_admin] = lambda: {"id": 1, "username": "root",
                                                       "token_type": "admin"}
    return app


async def test_api_put_validates_and_audits_failure(memdb, monkeypatch):
    import src.domains.mgmt.auth.audit as audit
    import src.domains.mgmt.routes.llm_broker_admin as api

    s.ensure_table()
    rows = []
    monkeypatch.setattr(audit, "log_audit", lambda et, **kw: rows.append((et, kw)))

    app = _admin_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.put("/api/admin/llm-broker",
                        json={"mode": "external", "broker_url": ""})
        assert r.status_code == 400
        assert rows and rows[-1][1]["detail"]["result"] == "rejected", "失败必须留审计"

        r = await c.put("/api/admin/llm-broker",
                        json={"mode": "external", "broker_url": "https://h/llm-gw"})
        assert r.status_code == 200
        assert rows[-1][1]["detail"]["result"] == "ok"
        assert rows[-1][1]["detail"]["after"]["mode"] == "external"


async def test_api_get_never_leaks_secret(memdb, monkeypatch):
    import src.domains.mgmt.routes.llm_broker_admin as api

    s.ensure_table()
    monkeypatch.setenv("GRAPE_LLM_TOKEN_SECRET", "super-secret-value")
    app = _admin_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/api/admin/llm-broker")
        assert r.status_code == 200
        body = r.json()
        assert body["secret_configured"] is True
        assert "super-secret-value" not in r.text, "secret 值绝不出现在响应里"


def test_dataplane_path_resolution_order(memdb):
    s.update_settings("external", "https://main.example.com/llm-gw", "admin",
                      dataplane_path="/llm-gw-r")
    cur = s.get_settings(force=True)
    assert cur["dataplane_path"] == "/llm-gw-r"
    assert s.resolve_dataplane_path(cur) == "/llm-gw-r"
    assert s.resolve_dataplane_path({"dataplane_path": ""}) == "/llm-gw"
    assert s.resolve_dataplane_path({}) == "/llm-gw"
    assert s.resolve_dataplane_path({"dataplane_path": "no-slash"}) == "/llm-gw"


def test_resolve_target_uses_dataplane_path(memdb):
    s.update_settings("external", "https://main.example.com/llm-gw", "admin",
                      dataplane_path="/llm-gw-r")
    s.invalidate_cache()
    mode, target, reason = s.resolve_target("http://127.0.0.1:8090")
    assert (mode, reason) == ("external", "")
    assert target == "http://127.0.0.1:8090/llm-gw-r", target
    s.update_settings("external", "https://main.example.com/llm-gw", "admin",
                      dataplane_path="")
    s.invalidate_cache()
    _, target, _ = s.resolve_target("http://127.0.0.1:8090")
    assert target == "http://127.0.0.1:8090/llm-gw"


def test_update_settings_validates_path(memdb):
    import pytest
    with pytest.raises(ValueError):
        s.update_settings("external", "https://main.example.com/llm-gw", "admin",
                          dataplane_path="no-slash")
    with pytest.raises(ValueError):
        s.update_settings("external", "https://main.example.com/llm-gw", "admin",
                          dataplane_path="/llm gw")
    s.update_settings("external", "https://main.example.com/llm-gw", "admin",
                      dataplane_path="/llm-gw-r")
    cur = s.update_settings("external", "https://main.example.com/llm-gw", "admin")
    assert cur["dataplane_path"] == "/llm-gw-r", "不提交该字段时前缀不被清空"
    cur = s.update_settings("external", "https://main.example.com/llm-gw", "admin",
                             dataplane_path="")
    assert cur["dataplane_path"] == ""



def test_fallback_entry_appends_path_prefix(memdb):
    s.update_settings("external", "https://main.example.com", "admin",
                      dataplane_path="/llm-gw-r")
    s.invalidate_cache()
    mode, target, reason = s.resolve_target("")
    assert (mode, reason) == ("external", "")
    assert target == "https://main.example.com/llm-gw-r", target
    s.update_settings("external", "https://main.example.com", "admin",
                      dataplane_path="/llm-gw")
    s.invalidate_cache()
    _, target, _ = s.resolve_target("")
    assert target == "https://main.example.com/llm-gw", target


def test_legacy_broker_url_with_prefix_tail_is_stripped(memdb):
    cur = s.update_settings("external", "https://main.example.com/llm-gw", "admin")
    assert cur["broker_url"] == "https://main.example.com", "写侧已规整为 origin"
    assert s._strip_trailing_gateway("https://main.example.com/llm-gw") == "https://main.example.com"
    assert s._strip_trailing_gateway("http://127.0.0.1:8090/llm-gw-r") == "http://127.0.0.1:8090"
    assert s._strip_trailing_gateway("https://main.example.com") == "https://main.example.com"
    assert s._strip_trailing_gateway("") == ""
    s.update_settings("external", "https://main.example.com", "admin",
                      dataplane_path="/llm-gw-r")
    s.invalidate_cache()
    _, target, reason = s.resolve_target("")
    assert reason == ""
    assert target == "https://main.example.com/llm-gw-r", target


def test_update_settings_normalizes_url_to_origin(memdb):
    cur = s.update_settings("external", "https://main.example.com/llm-gw", "admin")
    assert cur["broker_url"] == "https://main.example.com", cur["broker_url"]
    cur = s.update_settings("external", "http://127.0.0.1:8090/llm-gw", "admin")
    assert cur["broker_url"] == "http://127.0.0.1:8090"



def test_mode_roundtrip_keeps_origin(memdb):
    s.ensure_table()
    out = s.update_settings("external", "http://127.0.0.1:8090", "admin")
    assert out["broker_url"] == "http://127.0.0.1:8090"
    out = s.update_settings("embedded", "http://127.0.0.1:8090", "admin")
    assert out["mode"] == "embedded"
    assert out["broker_url"] == "http://127.0.0.1:8090", "embedded 保存把 origin 清了"
    mode, target, reason = s.resolve_target("http://task.example.com")
    assert (mode, reason) == ("embedded", "") and target == "http://task.example.com"
    out = s.update_settings("external", "http://127.0.0.1:8090", "admin")
    assert out["mode"] == "external"
    mode, target, reason = s.resolve_target("")
    assert (mode, reason) == ("external", "") and target == "http://127.0.0.1:8090/llm-gw"
    out = s.update_settings("embedded", "", "admin")
    assert out["broker_url"] == ""
