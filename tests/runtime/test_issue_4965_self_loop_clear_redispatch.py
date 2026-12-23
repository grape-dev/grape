"""Issue #4965：自循环拦截事件的 owner/维护者受控清除并重派。

覆盖：
- 非本仓/非管理方调用清除分支 → 403（repo_role_required），留痕保留；
- 管理方但未填写原因 → 400（reason_required），留痕保留；
- 管理方 + 原因 → 重派成功后才删除本事件 event_skipped 留痕、清除台账命中、写审计，
  清除后拦截判定不再命中（重派守卫放行）；
- 重派失败 → 标记保留（不产生「已清除未重派」半完成态）；
- 未携带清除意图的重派仍按原 409 拒绝，错误体携带可点击自助入口标识；
- 未拦截事件不受影响（不产生 clearselfloop 入口）。
"""
import sqlite3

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
    monkeypatch.setattr("src.api.deps.check_repo_write_access", lambda *a, **k: None)
    # 操作者判据固定为不可用，使留痕成为唯一判定源，用例不依赖实库 bot 名单
    # 与配置级别解析。
    monkeypatch.setattr(ev, "_self_loop_actor_verdict", lambda evt, actor: None)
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


def test_manager_clear_after_success_removes_marker_and_ledger_writes_audit(env, monkeypatch):
    """Spec-P1：重派成功后才清除（_finalize_self_loop_clear 是成功后的提交动作）。"""
    _seed_skipped(env)
    _as_manager(monkeypatch, allowed=True)
    seen = _capture_audit(monkeypatch)
    monkeypatch.setattr(ev, "_load_event", lambda seq: _evt())
    counts = ev._finalize_self_loop_clear(
        4965001, {"id": "u-owner", "username": "owner"}, "确认误拦，清理后重派")
    assert counts.get("cleared_skipped") == 1
    assert counts.get("clear_scope") == "issue_type_level"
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


def test_clear_is_skipped_when_redispatch_fails(env, monkeypatch):
    """Spec-P1：下游 409（如 #4088 幂等守卫）/入队失败时不得清除标记。"""
    _seed_skipped(env)
    _as_manager(monkeypatch, allowed=True)
    monkeypatch.setattr(ev, "_load_event", lambda seq: _evt())
    monkeypatch.setattr(ev, "_redispatch_audit_repo_key", lambda seq: RK)
    monkeypatch.setattr(ev, "_audit_admin_action", lambda *a, **kw: None)
    monkeypatch.setattr(ev, "_redispatch_log_failure", lambda *a, **kw: None)

    def _fail(**kwargs):
        raise HTTPException(status_code=409, detail={"code": 409, "message": "重复评论派发"})

    monkeypatch.setattr(ev, "_redispatch_event", _fail)
    with pytest.raises(HTTPException) as ei:
        ev._run_redispatch(4965001, local_only=False,
                           user={"id": "u-owner", "username": "owner"},
                           skip_debounce=False, clear_self_loop=True,
                           reason="确认误拦，清理后重派")
    assert ei.value.status_code == 409
    assert "outbound_ledger_hit" in _skipped_reasons(env)


def test_clear_runs_only_after_redispatch_success(env, monkeypatch):
    """Spec-P1：重派成功路径才调用清除，并把清除结果附到回执。"""
    _seed_skipped(env)
    _as_manager(monkeypatch, allowed=True)
    monkeypatch.setattr(ev, "_load_event", lambda seq: _evt())
    monkeypatch.setattr(ev, "_redispatch_audit_repo_key", lambda seq: RK)
    monkeypatch.setattr(ev, "_audit_admin_action", lambda *a, **kw: None)
    monkeypatch.setattr(ev, "_redispatch_replay_store", lambda *a, **kw: None)
    monkeypatch.setattr(outbound_ledger, "forget_outbound", lambda *a: 1)
    monkeypatch.setattr(ev, "_redispatch_event", lambda **kw: {"task_id": "t-4965"})
    result = ev._run_redispatch(4965001, local_only=False,
                                user={"id": "u-owner", "username": "owner"},
                                skip_debounce=False, clear_self_loop=True,
                                reason="确认误拦，清理后重派")
    assert result.get("task_id") == "t-4965"
    assert (result.get("self_loop_cleared") or {}).get("cleared_skipped") == 1
    assert _skipped_reasons(env) == []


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


def test_human_comment_not_blocked_by_other_actors_skipped_rows(env, monkeypatch):
    """同 Issue 同类型的留痕只属别人（bot 回声）时，人类评论的重派必须放行。"""
    _seed_skipped(env, reason="self_loop")
    _as_manager(monkeypatch, allowed=True)
    monkeypatch.setattr(ev, "_self_loop_actor_verdict", lambda evt, actor: "")
    info = ev._self_loop_block_info(_evt(actor="realuser"))
    assert info.get("blocked") is False
    assert info.get("source") == ""


def test_actor_verdict_path_a_uses_bot_usernames(monkeypatch):
    """路径 A 判据与首派同源：操作者在全局 bot 名单里才命中。"""
    monkeypatch.setattr(mgmt_public, "get_all_bot_usernames", lambda: ["grapedev-bot"])
    monkeypatch.setattr(ev, "_self_loop_path_b_verdict", lambda evt, actor: False)
    assert ev._self_loop_actor_verdict(_evt(), "grapedev-bot") == "self_loop"
    assert ev._self_loop_actor_verdict(_evt(), "realuser") == ""


@pytest.mark.parametrize("evt_type,content_type", [
    ("issue_opened", "issue"),
    ("issue_updated", "issue_edit"),
    ("issue_closed", "issue_close"),
    ("issue_reopened", "issue_meta"),
    ("issue_assigned", "issue_meta"),
    ("issue_labeled", "issue_meta"),
])
def test_issue_family_meta_matches_read_side_coords(evt_type, content_type):
    """Spec（QA 第 7 轮）：issue 族清除坐标必须与读侧台账护栏同源。

    issue_opened/updated/closed 的 object_attributes 只有 iid/number、没有 id，
    旧实现复用评论态提取会得到空 content_id → 台账行永远清不掉。
    """
    payload = {
        "object_attributes": {"iid": 42, "number": 42, "description": "正文"},
        "issue": {"number": 42},
    }
    prov, ct, cid = ev._self_loop_event_meta(
        {"repo_key": RK, "event_type": evt_type, "payload": payload})
    assert (prov, ct, cid) == ("gitcode", content_type, "42")


def test_comment_meta_uses_comment_id():
    payload = {"object_attributes": {"iid": 42, "note": "x", "id": "9001"}}
    prov, ct, cid = ev._self_loop_event_meta(
        {"repo_key": RK, "event_type": "issue_comment", "payload": payload})
    assert (prov, ct, cid) == ("gitcode", "issue_comment", "9001")
