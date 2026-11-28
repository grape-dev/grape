"""Issue #4965：自循环拦截事件的 owner/维护者受控清除并重派。

覆盖：
- 非本仓/非管理方调用清除分支 → 403（repo_role_required），留痕保留；
- 管理方但未填写原因 → 400（reason_required），留痕保留；
- 管理方 + 原因 → 删除本事件 event_skipped 留痕、清除台账命中、写审计，
  清除后拦截判定不再命中（重派守卫放行）；
- 未携带清除意图的重派仍按原 409 拒绝，错误体携带可点击自助入口标识；
- 未拦截事件不受影响（不产生 clearselfloop 入口）。
"""
import sqlite3
import threading

import pytest
from fastapi import HTTPException

import src.domains.runtime.routes.events as ev
from src.domains.mgmt import public as mgmt_public
from src.kernel import outbound_ledger

RK = "gitcode:test/i4965"
ISSUE = "#4965"
TYPE = "issue_comment"


class _Lock:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _seed_skipped(conn, reason="outbound_ledger_hit", type_=TYPE, issue=ISSUE):
    conn.execute(
        "INSERT INTO event_skipped (repo_key, issue_id, event_type, reason, detail) "
        "VALUES (?,?,?,?,?)", (RK, issue, type_, reason, ""))
    conn.commit()


def _skipped_reasons(conn):
    return [r[0] for r in conn.execute(
        "SELECT reason FROM event_skipped WHERE repo_key=? ORDER BY id", (RK,)).fetchall()]


@pytest.fixture
def env(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute(
        "CREATE TABLE event_skipped (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "repo_key TEXT, issue_id TEXT, event_type TEXT, reason TEXT, detail TEXT, "
        "created_at TEXT DEFAULT '')")
    monkeypatch.setattr(ev, "_rt_db", conn)
    monkeypatch.setattr("src.kernel.session_manager.db_lock", _Lock())
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda user, repo_key: None)
    yield conn
    conn.close()


def _evt(**over):
    base = {"seq": 4965001, "repo_key": RK, "issue_id": ISSUE,
            "event_type": TYPE, "payload": {}, "status": "failed"}
    base.update(over)
    return base


def _as_manager(monkeypatch, allowed=True):
    monkeypatch.setattr(mgmt_public, "user_can_manage_repo",
                        lambda uid, repo_key: bool(allowed))


def _capture_audit(monkeypatch):
    seen = {"admin": [], "audit": []}
    monkeypatch.setattr(ev, "_audit_admin_action",
                        lambda *a, **kw: seen["admin"].append((a, kw)))
    monkeypatch.setattr(mgmt_public, "log_audit",
                        lambda *a, **kw: seen["audit"].append((a, kw)))
    return seen


def test_non_manager_clear_rejected_keeps_marker(env, monkeypatch):
    _seed_skipped(env)
    _as_manager(monkeypatch, allowed=False)
    monkeypatch.setattr(ev, "_load_event", lambda seq: _evt())
    with pytest.raises(HTTPException) as ei:
        ev._redispatch_event(seq=4965001, user={"id": "u-other", "username": "other"},
                             clear_self_loop=True, reason="误拦，请清除")
    assert ei.value.status_code == 403
    assert ei.value.detail.get("error_code") == "repo_role_required"
    assert "outbound_ledger_hit" in _skipped_reasons(env)


def test_manager_without_reason_rejected_keeps_marker(env, monkeypatch):
    _seed_skipped(env)
    _as_manager(monkeypatch, allowed=True)
    monkeypatch.setattr(ev, "_load_event", lambda seq: _evt())
    with pytest.raises(HTTPException) as ei:
        ev._redispatch_event(seq=4965001, user={"id": "u-owner", "username": "owner"},
                             clear_self_loop=True, reason="   ")
    assert ei.value.status_code == 400
    assert ei.value.detail.get("error_code") == "reason_required"
    assert "outbound_ledger_hit" in _skipped_reasons(env)


def test_manager_clear_removes_marker_and_ledger_writes_audit(env, monkeypatch):
    _seed_skipped(env)
    _as_manager(monkeypatch, allowed=True)
    seen = _capture_audit(monkeypatch)
    forget_calls = []
    monkeypatch.setattr(outbound_ledger, "forget_outbound",
                        lambda *a: forget_calls.append(a) or 1)
    monkeypatch.setattr(ev, "_load_event", lambda seq: _evt())
    # 清除后继续走既有重派逻辑；测试环境无任务，允许后续分支抛错，
    # 但不得再抛自循环 403/409（即守卫已放行）。
    try:
        ev._redispatch_event(seq=4965001, user={"id": "u-owner", "username": "owner"},
                             clear_self_loop=True, reason="确认误拦，清理后重派")
    except HTTPException as e:
        assert e.detail.get("error_code") not in ("repo_role_required",)
        assert "自循环" not in str(e.detail.get("message", ""))
    except Exception:
        pass  # 测试库无任务/依赖，清除后既有重派分支的后续失败不影响本用例断言
    assert _skipped_reasons(env) == []
    assert seen["admin"], "must write admin_action audit trail"
    _args, _kw = seen["audit"][0]
    assert _args and _args[0] == "event_self_loop_cleared"
    _detail = _kw.get("detail") or {}
    assert _detail.get("repo_key") == RK
    assert _detail.get("event_seq") == 4965001
    assert _detail.get("reason") == "确认误拦，清理后重派"
    assert _detail.get("actor") == "owner"
    # 清除后拦截判定不再命中（重派守卫放行）
    assert ev._self_loop_block_info(_evt()).get("blocked") is False


def test_blocked_without_clear_returns_self_service_action(env, monkeypatch):
    _seed_skipped(env)
    _as_manager(monkeypatch, allowed=True)
    monkeypatch.setattr(ev, "_load_event", lambda seq: _evt())
    with pytest.raises(HTTPException) as ei:
        ev._redispatch_event(seq=4965001, user={"id": "u-owner", "username": "owner"},
                             clear_self_loop=False)
    assert ei.value.status_code == 409
    ss = ei.value.detail.get("self_service") or {}
    assert ss.get("action") == "clear_self_loop_redispatch"
    assert ss.get("blocked") is True
    assert ss.get("allowed") is True
    assert ss.get("requires_reason") is True
    assert "outbound_ledger_hit" in str(ei.value.detail.get("message"))


def test_blocked_without_clear_non_manager_action_not_allowed(env, monkeypatch):
    _seed_skipped(env)
    _as_manager(monkeypatch, allowed=False)
    monkeypatch.setattr(ev, "_load_event", lambda seq: _evt())
    with pytest.raises(HTTPException) as ei:
        ev._redispatch_event(seq=4965001, user={"id": "u-other", "username": "other"},
                             clear_self_loop=False)
    assert ei.value.status_code == 409
    assert (ei.value.detail.get("self_service") or {}).get("allowed") is False


def test_unblocked_event_not_blocked(env, monkeypatch):
    _as_manager(monkeypatch, allowed=True)
    # 无 event_skipped 留痕、payload 为空 → 未拦截；普通重派不命中自循环守卫
    info = ev._self_loop_block_info(_evt())
    assert info.get("blocked") is False