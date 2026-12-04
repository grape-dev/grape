"""PR #2865 QA F1 回归：/chat/config 降级显式化（engines_degraded / engines_unavailable_reason）。

背景（#3857 已在 engine-onboarding 面裁定）：「查询失败」与「确实无引擎」不得同形。
chat 的 /chat/config 取数失败时 backends 可为空，此前响应体不含任何降级标记——
前端把故障误显示成「请先接入引擎」（主动误导）。

本文件守住：
1. 正常路径（runtime 域可读）：engines_degraded=False、engines_unavailable_reason="";
2. 真空引擎（可读但零候选）：engines_degraded 仍为 False（空列表语义成立）;
3. 降级路径（query_engines 抛异常）：engines_degraded=True 且
   engines_unavailable_reason="query_failed"，_backends 允许为空但语义可区分;
4. 降级时响应其余字段（backend/bound/skill/im）不受影响，接口不 5xx。
"""
import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user, get_current_user_or_api_key
from src.kernel.session_manager import db, db_lock

UID = 286501
USERNAME = "issue2865_qa_tester"


@pytest.fixture(autouse=True)
def _client(monkeypatch):
    # QA round-4 O3：teardown 清理本套件种子（agent_runtimes / runtime_credentials /
    # engine_capabilities），避免同进程跑多套件时污染后续用例。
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
        # chat 角色过滤按 engine_capabilities tag（agent_type='chat' 或 'all'）
        c.execute("INSERT OR REPLACE INTO engine_capabilities (runtime_id, tag, enabled) "
                  "VALUES (?, 'chat', 1)", (rid,))
        db.commit()
        return rid


def test_normal_path_not_degraded(_client):
    """正常路径：runtime 域可读且有引擎 → degraded=False，引擎出现在 _backends。"""
    rid = _seed_worker_engine()
    r = _client.get("/api/chat/config")
    assert r.status_code == 200
    data = r.json()
    assert data["engines_degraded"] is False
    assert data["engines_unavailable_reason"] == ""
    assert any(b.get("runtime_id") == rid for b in data["_backends"])


def test_truly_empty_engines_not_degraded(_client):
    """真空引擎（可读但零候选）→ degraded=False：空列表语义成立，前端可放心引导接入。"""
    r = _client.get("/api/chat/config")
    assert r.status_code == 200
    data = r.json()
    assert data["engines_degraded"] is False
    assert data["_backends"] == []


def test_query_failure_marks_degraded_with_reason(_client, monkeypatch):
    """降级路径（public 层注入）：query_engines_status 整体失败 → degraded=True +
    reason=query_failed，与「确实无引擎」可区分（#3857 口径），其余字段不受影响、
    接口不 5xx。"""
    import src.domains.runtime.public as rt_public

    def _boom(*a, **kw):
        raise RuntimeError("simulated runtime-domain read failure")

    # chat.py 在函数体内 from src.domains.runtime.public import query_engines_status，
    # 每次调用重新解析——patch public 模块属性即可拦住。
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
    """PR #2865 QA round-6 F1（真实故障注入，防假绿）：故障注入在 engine_select
    取数层（_db 返回的连接），验证 `_raise_on_failure` 上抛 → public 层转 degraded
    → /chat/config 的 engines_degraded **可达**。此前注入点在 public 包装层，
    底层 `except → return []` 吞异常导致真实 DB 读失败永远显示「请先接入引擎」。"""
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
    """PR #2865 QA round-7 F1（函数本级直连断言）：query_engines_status 必须返回
    契约字典（而非抛 AttributeError），且两档 reason 可达——
    runtime 域不可用 → runtime_domain_unavailable；其它读失败 → query_failed。
    round-6 的 `_es.db_registry` 属性不存在，故障时抛 AttributeError 连内层
    except 都接不住，两档分叉恒不可达；改用 public 模块级 db_registry 后修复。"""
    import src.domains.runtime.public as rt_public
    from src.domains.runtime.engine import engine_select as es

    def _boom(*a, **kw):
        raise RuntimeError("simulated fetch failure")

    monkeypatch.setattr(es, "query_engines", _boom)
    # 档1：route_of 正常 → query_failed
    st = rt_public.query_engines_status("", "global")
    assert st == {"engines": [], "degraded": True, "reason": "query_failed"}, st
    # 档2：route_of 抛 DomainUnavailable → runtime_domain_unavailable
    class _DomainUnavailable(Exception):
        pass
    monkeypatch.setattr(rt_public.db_registry, "DomainUnavailable", _DomainUnavailable)
    def _route_unavailable(*a, **kw):
        raise _DomainUnavailable("runtime domain down")
    monkeypatch.setattr(rt_public.db_registry, "route_of", _route_unavailable)
    st2 = rt_public.query_engines_status("", "global")
    assert st2 == {"engines": [], "degraded": True, "reason": "runtime_domain_unavailable"}, st2


def test_send_path_unavailable_reply_names_both_causes():
    """PR #2865 QA round-4 REQ-D06（用户裁定）：resolve_chat_engine 返回 None 无法区分
    「引擎查询失败」与「确实无引擎」——发送路径（含 IM 路径）的不可用文案必须两个成因
    都讲，不得退回「无可用引擎，请先在…」的单因误导断言。"""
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
