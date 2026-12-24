import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user, get_current_user_or_api_key
from src.kernel.session_manager import db, db_lock

UID = 286501
USERNAME = "issue2865_qa_tester"


@pytest.fixture(autouse=True)
def _client(monkeypatch):
    with db_lock:
        cur = db.cursor()
        cur.execute("DELETE FROM agent_runtimes")
        cur.execute("DELETE FROM runtime_credentials")
        cur.execute("DELETE FROM engine_capabilities WHERE runtime_id IN "
                    "(SELECT id FROM agent_runtimes)")
        db.commit()

    def _fake_user():
        return {"id": UID, "username": USERNAME}

    app.dependency_overrides[get_current_user] = _fake_user
    app.dependency_overrides[get_current_user_or_api_key] = _fake_user
    yield TestClient(app)
    app.dependency_overrides.clear()
    with db_lock:
        cur = db.cursor()
        cur.execute("DELETE FROM engine_capabilities WHERE tag='chat' AND runtime_id NOT IN "
                    "(SELECT id FROM agent_runtimes)")
        cur.execute("DELETE FROM agent_runtimes WHERE name='opencode' AND credential_id IN "
                    "(SELECT id FROM runtime_credentials WHERE token_hash='h2865')")
        cur.execute("DELETE FROM runtime_credentials WHERE token_hash='h2865'")
        db.commit()


def _seed_worker_engine():
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO runtime_credentials (token_hash, name, device_name, scope, status) "
                  "VALUES ('h2865', 'issue2865-dev', 'issue2865-dev', 'global', 'active')")
        cid = c.lastrowid
        c.execute("INSERT INTO agent_runtimes (name, credential_id, installed, healthy, status, scope) "
                  "VALUES ('opencode', ?, 1, 1, 'online', 'global')", (cid,))
        rid = c.lastrowid
        c.execute("INSERT OR REPLACE INTO engine_capabilities (runtime_id, tag, enabled) "
                  "VALUES (?, 'chat', 1)", (rid,))
        db.commit()
        return rid


def test_normal_path_not_degraded(_client):
    rid = _seed_worker_engine()
    r = _client.get("/api/chat/config")
    assert r.status_code == 200
    data = r.json()
    assert data["engines_degraded"] is False
    assert data["engines_unavailable_reason"] == ""
    assert any(b.get("runtime_id") == rid for b in data["_backends"])


def test_truly_empty_engines_not_degraded(_client):
    r = _client.get("/api/chat/config")
    assert r.status_code == 200
    data = r.json()
    assert data["engines_degraded"] is False
    assert data["_backends"] == []


def test_query_failure_marks_degraded_with_reason(_client, monkeypatch):
    import src.domains.runtime.public as rt_public

    def _boom(*a, **kw):
        raise RuntimeError("simulated runtime-domain read failure")

    monkeypatch.setattr(rt_public, "query_engines_status", _boom)
    r = _client.get("/api/chat/config")
    assert r.status_code == 200
    data = r.json()
    assert data["engines_degraded"] is True
    assert data["degraded"] is True, "degraded 别名必须与 engines_degraded 同值（QA round-4 F2）"
    assert data["engines_unavailable_reason"] == "query_failed"
    assert isinstance(data["backend"], dict)
    assert "im" in data
    assert "skill" in data


def test_real_db_read_failure_reaches_degraded(_client, monkeypatch):
    import threading
    from src.domains.runtime.engine import engine_select as es

    class _BoomCursor:
        def execute(self, *a, **kw):
            raise RuntimeError("simulated low-level DB read failure")
        def fetchall(self):
            return []
        def fetchone(self):
            return None
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            return False

    class _BoomDb:
        def cursor(self):
            return _BoomCursor()

    monkeypatch.setattr(es, "_db", lambda: (_BoomDb(), threading.Lock()))
    r = _client.get("/api/chat/config")
    assert r.status_code == 200
    data = r.json()
    assert data["engines_degraded"] is True, (
        "真实 DB 读失败必须置 degraded（QA round-6 F1：底层吞异常曾使其不可达）")
    assert data["degraded"] is True
    assert data["engines_unavailable_reason"] in ("query_failed", "runtime_domain_unavailable")


def test_query_engines_status_reason_tiers(monkeypatch):
    import src.domains.runtime.public as rt_public
    from src.domains.runtime.engine import engine_select as es

    def _boom(*a, **kw):
        raise RuntimeError("simulated fetch failure")

    monkeypatch.setattr(es, "query_engines", _boom)
    st = rt_public.query_engines_status("", "global")
    assert st == {"engines": [], "degraded": True, "reason": "query_failed"}, st
    class _DomainUnavailable(Exception):
        pass
    monkeypatch.setattr(rt_public.db_registry, "DomainUnavailable", _DomainUnavailable)
    def _route_unavailable(*a, **kw):
        raise _DomainUnavailable("runtime domain down")
    monkeypatch.setattr(rt_public.db_registry, "route_of", _route_unavailable)
    st2 = rt_public.query_engines_status("", "global")
    assert st2 == {"engines": [], "degraded": True, "reason": "runtime_domain_unavailable"}, st2


def test_send_path_unavailable_reply_names_both_causes():
    import re as _re
    import pathlib
    from src.domains.runtime.routes import chat as chat_routes_mod
    const = chat_routes_mod.CHAT_ENGINE_UNAVAILABLE_REPLY
    assert "查询失败" in const, f"发送路径不可用文案必须讲「查询失败」成因: {const!r}"
    assert "无可用引擎" in const, f"发送路径不可用文案必须讲「无可用引擎」成因: {const!r}"
    assert "重试" in const, f"文案应引导重试（查询失败可自愈）: {const!r}"
    repo_root = pathlib.Path(chat_routes_mod.__file__).resolve().parents[4]
    for rel in ("src/domains/runtime/routes/chat.py",
                "src/domains/runtime/im/handler_async.py"):
        text = (repo_root / rel).read_text(encoding="utf-8")
        assert not _re.search(r"无可用引擎，请先在|无可用 runtime，请先在|未配置本机直连或远端引擎", text), (
            f"{rel} 仍有单因误导文案残留")
        assert "CHAT_ENGINE_UNAVAILABLE_REPLY" in text, f"{rel} 应引用同源常量"
