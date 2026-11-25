"""Issue #2517 修复回归测试：

A. abort 的内部重派通道绕过 30s 幂等门（公共 API 防抖不变）
B. abort 重派结果顶层披露（成功 redispatched=True / 失败 redispatched=False + redispatch_error）
C. start 竞态检查：同 issue 存在更新 a2a_event → node_already_advanced 拒接；
   存在更新非 a2a 事件（如 admin_action）→ 不误拦。
"""

import time

import pytest
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.session_manager import db, db_lock
from src.domains.runtime.engine import takeover as svc

REPO = "gitcode:o/i2517"
USER = {"id": 1, "username": "tester", "auth_type": "api_key", "token": "x", "token_type": "api_key"}


def _cleanup():
    with db_lock:
        c = db.cursor()
        for sql, args in (
            ("DELETE FROM takeover_sessions WHERE repo_key=?", (REPO,)),
            ("DELETE FROM agent_tasks WHERE repo_key=?", (REPO,)),
            ("DELETE FROM events WHERE repo_key=?", (REPO,)),
            ("DELETE FROM issue WHERE repo_key=?", (REPO,)),
            ("DELETE FROM session_api_tokens WHERE session_key LIKE 'takeover:%'", ()),
            ("DELETE FROM task_messages WHERE task_id LIKE 't_i2517_%'", ()),
        ):
            try:
                c.execute(sql, args)
            except Exception:
                pass
        db.commit()


def _seed(issue_number=1, task_id="t_i2517_1", seq=9201):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, repo_key, issue_number, title, status, stage, owner_agent, scene_id, assignee) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (1, REPO, issue_number, "i2517 回归", "processing", "coding", "coding", "default", ""),
        )
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, issue_id, agent_type, status, source, title, payload) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (seq, REPO, "a2a_event", f"#{issue_number}", "coding", "running", "a2a", "t", "{}"),
        )
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, status, agent_type, skill, prompt, env_extra, cwd, "
            "runtime_id, event_seq, repo_key, issue_id, user_id, account, skill_files) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, f"ses_{issue_number}", "running", "coding", "implementation", "i2517", "{}",
             f"/tmp/i2517/{issue_number}/coding", 0, seq, REPO, f"#{issue_number}", 1, "", "{}"),
        )
        db.commit()


def _get(sql, args=()):
    with db_lock:
        c = db.cursor()
        c.execute(sql, args)
        return c.fetchone()


@pytest.fixture()
def client():
    _cleanup()
    app.dependency_overrides[get_current_user_or_api_key] = lambda: USER
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        _cleanup()


def _start(client, issue=1):
    return client.post("/api/takeover/sessions", json={
        "repo_key": REPO, "issue_number": str(issue), "platform": "grape-kit",
        "host": "test-host", "client_version": "0.3.2-test",
    })


# ---------------------------------------------------------------- A. 内部通道绕防抖

def test_public_channel_still_guarded_and_internal_bypasses(client):
    """同一 seq 的 30s 幂等键刚写入：公共通道 409，内部通道不因防抖被拦。"""
    from src.domains.runtime.routes import events as events_mod
    from src.domains.mgmt.user.db import set_meta_value

    _seed()
    set_meta_value("redispatch:9201", str(time.time()))  # 刚重派过（<30s）

    # 公共通道（HTTP）：防抖仍生效 —— 用户级 API 行为不变
    r = client.post("/api/events/9201/redispatch")
    assert r.status_code == 409, r.text
    assert "已重新派发过" in r.text

    # 内部通道：不得因 30s 幂等门被拦（其它失败可接受——本测试只证防抖放行）
    try:
        events_mod.redispatch_event_internal(9201, USER)
    except Exception as e:  # noqa: BLE001
        assert "已重新派发过" not in str(e), "内部通道不应被 30s 幂等门拦截（#2517 缺陷复现）"


# ---------------------------------------------------------------- B. abort 顶层披露

def test_abort_happy_path_discloses_redispatched(client, monkeypatch):
    from src.domains.runtime.routes import events as events_mod
    _seed()
    sid = _start(client).json()["takeover_id"]

    monkeypatch.setattr(
        events_mod, "redispatch_event_internal",
        lambda seq, user: {"status": "redispatched", "task_id": "t_new_1", "event_seq": seq})

    res = svc.abort_takeover(session_id=sid, user=USER, reason="回归-成功路径")
    assert res["ok"] and res["status"] == "aborted"
    assert res["redispatched"] is True
    assert res["redispatch"]["task_id"] == "t_new_1"


def test_abort_redispatch_failure_disclosed_top_level(client, monkeypatch):
    from fastapi import HTTPException
    from src.domains.runtime.routes import events as events_mod
    _seed()
    sid = _start(client).json()["takeover_id"]

    def _boom(seq, user):
        raise HTTPException(status_code=409, detail={"code": 409, "message": "已重新派发过，请 30s 后再试"})

    monkeypatch.setattr(events_mod, "redispatch_event_internal", _boom)

    res = svc.abort_takeover(session_id=sid, user=USER, reason="回归-失败路径")
    assert res["ok"] and res["status"] == "aborted"
    # 顶层披露：调用方不挖嵌套也能发现链未恢复
    assert res["redispatched"] is False
    assert "redispatch_error" in res and "409" in res["redispatch_error"]


def test_abort_no_redispatch_reports_false(client):
    _seed()
    sid = _start(client).json()["takeover_id"]
    res = svc.abort_takeover(session_id=sid, user=USER, reason="只停不重派", redispatch=False)
    assert res["redispatched"] is False
    assert "redispatch_error" not in res


# ---------------------------------------------------------------- C. start 竞态检查

def test_start_warns_when_node_advanced(client):
    """同 issue 存在更新的 a2a_event（链已交棒）→ 放行（平台 already_dispatched 语义）
    但 bundle.warnings 必须披露 node_already_advanced（#2517 补充发现 #2）。"""
    _seed()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, issue_id, agent_type, status, source, title, payload) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (9202, REPO, "a2a_event", "#1", "qa", "running", "a2a", "t", "{}"),
        )
        db.commit()
    r = _start(client)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"]
    warnings = body.get("warnings") or []
    assert any("node_already_advanced" in str(w) for w in warnings), warnings
    # 会话持久化里也带该警告（重连/面板可见）
    import json as _j
    wj = _get("SELECT warnings_json FROM takeover_sessions WHERE id=?", (body["takeover_id"],))[0]
    assert "node_already_advanced" in (wj or "")


def test_start_allows_when_only_non_a2a_newer_event(client):
    """更新的非 a2a 事件（如 admin_action）不触发竞态拒接——避免误拦正常接管。"""
    _seed()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, issue_id, agent_type, status, source, title, payload) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (9203, REPO, "admin_action", "#1", "", "", "admin", "t", "{}"),
        )
        db.commit()
    r = _start(client)
    assert r.status_code == 200, r.text
    assert r.json()["ok"] and not r.json().get("reused")
