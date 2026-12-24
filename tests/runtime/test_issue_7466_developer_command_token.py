"""Issue #7466：开发者指令只认独立成行的显式 token，中文状态描述不再是指令。"""
import json
import sqlite3
import sys
import threading

import pytest


class _DbProxy:
    def __getattr__(self, attr):
        import src.kernel.session_manager as _sm
        return getattr(_sm.db, attr)


class _DbLockProxy:
    def __enter__(self):
        import src.kernel.session_manager as _sm
        self._real = _sm.db_lock
        return self._real.__enter__()

    def __exit__(self, *args):
        return self._real.__exit__(*args)


db = _DbProxy()
db_lock = _DbLockProxy()

_PATCH_DB_MODULES = (
    "src.kernel.session_manager", "src.domains.runtime.event_store",
    "src.domains.runtime.pipeline.event_pipeline",
    "src.domains.mgmt.user.db", "src.api.session_store",
    "src.domains.runtime.issues_center",
    "src.api.db_setup", "src.domains.runtime.routes.events",
)


@pytest.fixture(autouse=True)
def _mock_db(monkeypatch):
    import src.api.db_setup as _dbs
    _conn = sqlite3.connect(":memory:", check_same_thread=False)
    _lock = threading.RLock()
    for _name in _PATCH_DB_MODULES:
        _mod = sys.modules.get(_name)
        if _mod is None:
            continue
        monkeypatch.setattr(_mod, "db", _conn, raising=False)
        monkeypatch.setattr(_mod, "db_lock", _lock, raising=False)
    _dbs.init_database()
    try:
        _conn.execute("ALTER TABLE events ADD COLUMN org_id TEXT DEFAULT ''")
        _conn.commit()
    except Exception:
        pass
    yield
    try:
        from src.domains.runtime.pipeline.event_pipeline import wait_pi_refresh_drain
        wait_pi_refresh_drain(timeout=35.0)
    except Exception:
        pass
    _conn.close()


from src.domains.runtime.pipeline import event_pipeline as ep  # noqa: E402

RK = "gitcode:test/issue7466"
NUM = 7466


def _clean():
    with db_lock:
        c = db.cursor()
        for _sql in (
            "DELETE FROM events WHERE repo_key=?",
            "DELETE FROM event_skipped WHERE repo_key=?",
            "DELETE FROM event_active_guard WHERE repo_key=?",
            "DELETE FROM issue_state WHERE repo_key=?",
            "DELETE FROM issue WHERE repo_key=?",
            "DELETE FROM agent_tasks WHERE repo_key=?",
        ):
            try:
                c.execute(_sql, (RK,))
            except Exception:
                pass
        db.commit()


def _seed_issue(status="processing", title="需求标题"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status) VALUES (?,?,?,?,?,?,?)",
            (2, "realuser", RK, NUM, title, "desc", status))
        c.execute(
            "INSERT INTO issue_state (repo_key, issue_id, stage, owner_agent) VALUES (?,?,?,?)",
            (RK, f"#{NUM}", "coding", "coding"))
        db.commit()


def _issue_status():
    with db_lock:
        row = db.cursor().execute(
            "SELECT status FROM issue WHERE repo_key=? AND issue_number=?", (RK, NUM)).fetchone()
        return row[0] if row else None


def _skipped_rows():
    with db_lock:
        return db.cursor().execute(
            "SELECT reason, issue_id FROM event_skipped WHERE repo_key=? ORDER BY rowid",
            (RK,)).fetchall()


def _events():
    with db_lock:
        return db.cursor().execute(
            "SELECT seq, event_type, status, issue_id, agent_type FROM events "
            "WHERE repo_key=? ORDER BY seq", (RK,)).fetchall()


def _comment_payload(note, username="realuser", cid=88001):
    return {
        "object_kind": "note",
        "project": {"path_with_namespace": "test/issue7466"},
        "object_attributes": {
            "noteable_type": "Issue", "noteable_iid": NUM, "note": note, "id": cid},
        "user": {"username": username},
    }


def _run(note, username="realuser"):
    raw = json.dumps(_comment_payload(note, username=username)).encode()
    return ep.run_pipeline(raw, {"X-GitCode-Event": "Note Hook"},
                           account="test/issue7466", repo_key_override="test/issue7466")


def _forbid_confirm(monkeypatch):
    calls = []
    from src.domains.runtime import issues_center as ic
    monkeypatch.setattr(ic, "confirm_issue_done",
                        lambda *a, **k: calls.append((a, k)) or 0)
    return calls


def _capture_posts(monkeypatch):
    posts = []
    monkeypatch.setattr(ep, "_post_issue_comment_ledgered",
                        lambda *a, **k: posts.append((a, k)) or True)
    return posts


def _patch_normal_dispatch(monkeypatch):
    import src.domains.runtime.event_store as es
    dispatched = []
    posts = _capture_posts(monkeypatch)
    monkeypatch.setattr(es, "_resolve_org_id_before_lock", lambda rk: "")
    monkeypatch.setattr(ep, "_enqueue_pipeline_task",
                        lambda *a, **k: dispatched.append((a, k)) or "t_test")
    monkeypatch.setattr(ep, "_list_issue_comments_card", lambda *a, **k: [])
    return dispatched, posts


def _assert_normal_dispatch_and_reply(monkeypatch, res, dispatched, posts):
    assert res.get("ok") is True, res
    assert res.get("seq", 0) > 0, res
    assert dispatched, "normal comment must dispatch"
    assert any(r[0] == res["seq"] and r[1] == "issue_comment" for r in _events()), _events()
    monkeypatch.setattr(ep, "_list_issue_comments_card", lambda *a, **k: [])
    ep._post_result_to_issue_from_exec_done(
        "test/issue7466", f"#{NUM}", "正常回复内容", "bot_tok",
        res.get("skill") or "vod", RK, "t_test", res["seq"], {})
    assert any("正常回复内容" in str(a[2] if len(a) > 2 else "") for a, _k in posts), posts


def _assert_normal_comment(monkeypatch, note, title="需求标题"):
    _clean()
    _seed_issue(title=title)
    calls = _forbid_confirm(monkeypatch)
    dispatched, posts = _patch_normal_dispatch(monkeypatch)
    res = _run(note)
    assert calls == []
    assert _issue_status() == "processing"
    assert "user_confirm_done" not in [r[0] for r in _skipped_rows()]
    _assert_normal_dispatch_and_reply(monkeypatch, res, dispatched, posts)
    return res


def test_memo_body_with_natural_words_dispatches(monkeypatch):
    _assert_normal_comment(monkeypatch, "纪要：\n- T-11 任务完成\n- T-10 完成任务")


def test_report_title_exempts_bare_command(monkeypatch):
    _assert_normal_comment(monkeypatch, "进度同步\n/done", title="[晨会] 每日进度")


def test_report_first_line_exempts_bare_command(monkeypatch):
    _assert_normal_comment(monkeypatch, "纪要：\n/done")


def test_chinese_natural_language_alone_is_not_a_command(monkeypatch):
    _assert_normal_comment(monkeypatch, "任务完成")


def test_plain_text_is_not_a_command(monkeypatch):
    _assert_normal_comment(monkeypatch, "进度正常，等待构建结果")


def test_done_inside_sentence_is_not_a_command(monkeypatch):
    _assert_normal_comment(monkeypatch, "I will mark it /done once the build passes")


def test_explicit_done_traces_before_confirm(monkeypatch):
    _clean()
    _seed_issue()
    order = []
    from src.domains.runtime import issues_center as ic
    _real_confirm = ic.confirm_issue_done

    def _fake_confirm(*a, **k):
        order.append("confirm")
        return _real_confirm(*a, **k)

    monkeypatch.setattr(ic, "confirm_issue_done", _fake_confirm)
    monkeypatch.setattr(ep, "_post_issue_comment_ledgered",
                        lambda *a, **k: order.append("trace") or True)
    _run("/done")
    assert order == ["trace", "confirm"], order
    assert _issue_status() == "completed"
    assert ("user_confirm_done", f"#{NUM}") in _skipped_rows()


def test_bot_mention_triggers_command_on_report_issue(monkeypatch):
    _clean()
    _seed_issue(title="[晨会] 每日进度")
    monkeypatch.setattr("src.domains.mgmt.public.get_all_bot_usernames", lambda: ["grape_bot"])
    posts = _capture_posts(monkeypatch)
    _run("@grape_bot /done")
    assert _issue_status() == "completed"
    assert any("/done" in str(a[2] if len(a) > 2 else "") for a, _k in posts), posts
    assert ("user_confirm_done", f"#{NUM}") in _skipped_rows()


def test_cancel_noop_reply_matches_result(monkeypatch):
    _clean()
    _seed_issue(status="completed")
    posts = _capture_posts(monkeypatch)
    _run("/cancel")
    bodies = [str(a[2] if len(a) > 2 else "") for a, _k in posts]
    assert bodies and "无需取消" in bodies[-1] and "已取消" not in bodies[-1], bodies
    assert ("user_cancel", f"#{NUM}") in _skipped_rows()


def test_resume_noop_reply_matches_result(monkeypatch):
    _clean()
    _seed_issue(status="processing")
    posts = _capture_posts(monkeypatch)
    _run("/resume")
    bodies = [str(a[2] if len(a) > 2 else "") for a, _k in posts]
    assert bodies and "不处于可恢复状态" in bodies[-1], bodies
    assert "任务已恢复" not in bodies[-1], bodies
    assert ("user_resume_noop", f"#{NUM}") in _skipped_rows()


def test_issue_detail_exposes_confirm_done_skip(monkeypatch):
    _clean()
    _seed_issue(status="processing")
    _capture_posts(monkeypatch)
    _run("/done")
    import src.domains.runtime.routes.issues as ri
    import src.domains.runtime.pipeline_status as ps
    monkeypatch.setattr(ri, "_repo_keys_of", lambda o, r: [RK])
    monkeypatch.setattr(ri, "_enforce_session_repo_scope", lambda u, ks: None)
    monkeypatch.setattr(ri, "_repo_is_hosted", lambda o, r: True)
    monkeypatch.setattr(ri, "guard_repo_read", lambda *a, **k: None)
    monkeypatch.setattr(ri, "_issue_stage_map", lambda ks, numbers=None, **kw: {
        str(NUM): {"stage": "done", "internal_id": None, "title": "t", "issue_id": f"#{NUM}"}})
    monkeypatch.setattr(ri, "_task_status_map", lambda ks, numbers=None: {str(NUM): "completed"})
    monkeypatch.setattr(ri, "_group_events_by_issue", lambda ks, numbers=None: {str(NUM): []})
    monkeypatch.setattr(ri, "_issue_title_map", lambda ks, numbers=None: {str(NUM): "t"})
    monkeypatch.setattr(ri, "_resolve_issue_presence", lambda *a, **k: {
        "state": "exists", "vcs": None, "synced": False, "source": "ledger", "vcs_provider": ""})
    monkeypatch.setattr(ri, "_get_external_sync_status", lambda *a: None)
    monkeypatch.setattr(ri, "_issue_attachments_batch", lambda *a, **k: {})
    monkeypatch.setattr(ri, "_review_point_readonly", lambda *a, **k: {"status": "", "references": ""})
    monkeypatch.setattr(ri, "_pipeline_readout", lambda *a, **k: {
        "issue": {}, "summary": "", "status": "unknown", "segments": [],
        "seq_sources": [], "seq_source": "live", "as_of": "", "latest_seq": 0})
    monkeypatch.setattr(ri, "_issue_internal_id_by_number", lambda *a, **k: None)
    monkeypatch.setattr(ri, "_issue_stage_status_by_id", lambda *a, **k: None)
    monkeypatch.setattr(ri, "_issue_vcs_readback", lambda *a, **k: {
        "state": "", "labels": [], "priority": None, "issue_type": ""})
    monkeypatch.setattr(ri, "_issue_sync_fields", lambda *a, **k: {
        "vcs_check": "ok", "vcs_exists": True, "vcs_checked_at": ""})
    monkeypatch.setattr(ri, "_attach_person_nicknames", lambda *a, **k: None)
    monkeypatch.setattr(ps, "load_issue_business_status", lambda ks, n: ("done", "completed"))
    monkeypatch.setattr(ps, "load_segment_task_refs", lambda ks, seqs: {})
    monkeypatch.setattr(ps, "enrich_pipeline_business_status", lambda *a, **k: None)
    monkeypatch.setattr(ps, "_pipeline_segment_seqs", lambda p: [])
    monkeypatch.setattr(ps, "attach_observability", lambda *a, **k: None)
    out = ri.get_issue_detail("test", "issue7466", str(NUM),
                              user={"id": 1, "auth_type": "jwt"})
    assert any(r.get("reason") == "user_confirm_done"
               for r in out.get("skipped_events", [])), out.get("skipped_events")


def test_bot_done_comment_is_not_a_human_command(monkeypatch):
    _clean()
    _seed_issue()
    calls = _forbid_confirm(monkeypatch)
    import src.domains.mgmt.public as mgmt_public
    monkeypatch.setattr(mgmt_public, "get_all_bot_usernames", lambda: ["grape_bot"])
    _run("/done", username="grape_bot")
    assert calls == []
