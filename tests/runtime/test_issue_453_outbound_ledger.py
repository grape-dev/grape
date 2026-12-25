
import json

from unittest.mock import patch, MagicMock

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
    "src.kernel.session_manager", "src.domains.runtime.event_store", "src.domains.runtime.pipeline.event_pipeline",
    "src.domains.mgmt.user.db", "src.api.session_store", "src.domains.runtime.issues_center",
    "src.api.db_setup", "src.domains.runtime.routes.events", "src.api.token_resolver",
)

@pytest.fixture(autouse=True)
def _mock_db(monkeypatch):
    import sqlite3
    import src.kernel.session_manager as _sm
    import src.api.db_setup as _dbs
    _conn = sqlite3.connect(":memory:", check_same_thread=False)
    _lock = threading.RLock()
    _real_db, _real_lock = _sm.db, _sm.db_lock
    for _name in _PATCH_DB_MODULES:
        _mod = sys.modules.get(_name)
        if _mod is None:
            continue
        monkeypatch.setattr(_mod, "db", _conn, raising=False)
        monkeypatch.setattr(_mod, "db_lock", _lock, raising=False)
    _dbs.init_database()
    yield
    for _m in list(sys.modules.values()):
        try:
            if getattr(_m, "db", None) is _conn:
                _m.db = _real_db
            if getattr(_m, "db_lock", None) is _lock:
                _m.db_lock = _real_lock
        except Exception:
            pass
    try:
        from src.domains.runtime.pipeline.event_pipeline import wait_pi_refresh_drain
        if not wait_pi_refresh_drain(timeout=35.0):
            import logging
            logging.getLogger("devops-bot").warning(
                "test teardown: pi-refresh threads still in flight at close")
    except Exception:
        pass
    _conn.close()

from src.domains.runtime.pipeline import event_pipeline as ep

from src.kernel import outbound_ledger as ol

RK = "gitcode:test/i453led"

_clean_sql = [
    "DELETE FROM events WHERE repo_key LIKE 'gitcode:test/i453led%'",
    "DELETE FROM events WHERE repo_key LIKE 'github:test/i453gh%'",
    "DELETE FROM event_skipped WHERE repo_key LIKE 'gitcode:test/i453led%'",
    "DELETE FROM event_skipped WHERE repo_key LIKE 'github:test/i453gh%'",
    "DELETE FROM event_active_guard WHERE repo_key LIKE 'gitcode:test/i453led%'",
    "DELETE FROM event_active_guard WHERE repo_key LIKE 'github:test/i453gh%'",
    "DELETE FROM issue_state WHERE repo_key LIKE 'gitcode:test/i453led%'",
    "DELETE FROM issue_state WHERE repo_key LIKE 'github:test/i453gh%'",
    "DELETE FROM issue WHERE repo_key LIKE 'gitcode:test/i453led%'",
    "DELETE FROM issue WHERE repo_key LIKE 'github:test/i453gh%'",
    "DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test/i453led%'",
    "DELETE FROM agent_tasks WHERE repo_key LIKE 'github:test/i453gh%'",
    "DELETE FROM outbound_content_ledger WHERE repo_key LIKE 'gitcode:test/i453led%'",
    "DELETE FROM outbound_content_ledger WHERE repo_key LIKE 'github:test/i453gh%'",
]

def _clean():
    ol._ensure_table()
    with ol._TTL_LOCK:
        ol._TTL_SET.clear()
    with db_lock:
        c = db.cursor()
        for sql in _clean_sql:
            try:
                c.execute(sql)
            except Exception:
                pass
        db.commit()

def _run(payload: dict, header: str):
    raw = json.dumps(payload).encode()
    headers = {"X-GitCode-Event": header}
    return ep.run_pipeline(raw, headers, account="test/i453led", repo_key_override="test/i453led")

def _comment_payload(username: str, note="hello", num=5, cid=99901):
    return {
        "object_kind": "note",
        "project": {"path_with_namespace": "test/i453led"},
        "object_attributes": {"noteable_type": "Issue", "iid": num, "note": note, "id": cid},
        "issue": {"iid": num, "number": num},
        "user": {"username": username},
    }

def _issue_opened_payload(num=8, body="", cid=None):
    return {
        "object_kind": "issue",
        "project": {"path_with_namespace": "test/i453led"},
        "object_attributes": {"iid": num, "number": num, "description": body,
                              "action": "open", "id": cid or num},
        "user": {"username": "grape_bot"},
    }

def _skipped_reasons():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT reason FROM event_skipped WHERE repo_key=? ORDER BY rowid DESC LIMIT 5", (RK,))
        return [r[0] for r in c.fetchall()]

def _no_dispatch():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM events WHERE repo_key LIKE ?", (RK + "%",))
        return c.fetchone()[0] == 0

def test_ledger_hit_comment_skipped():
    _clean()
    ol.record_outbound("gitcode", RK, "issue_comment", "99901", issue_number="5")
    res = _run(_comment_payload("grape_bot", note="agent 回帖", cid=99901), "Note Hook")
    assert "outbound_ledger_hit" in _skipped_reasons(), _skipped_reasons()
    assert _no_dispatch()

def test_ledger_hit_pathb_user_identity():
    _clean()
    ol.record_outbound("gitcode", RK, "issue_comment", "99902", issue_number="5")
    res = _run(_comment_payload("realuser01", note="agent 代发（用户 token）", cid=99902), "Note Hook")
    assert "outbound_ledger_hit" in _skipped_reasons(), _skipped_reasons()
    assert _no_dispatch()

def test_ledger_hit_bot_name_drift():
    _clean()
    ol.record_outbound("gitcode", RK, "issue_comment", "99904", issue_number="5")
    with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_dev_bot"]):
        res = _run(_comment_payload("grape_bot", note="[Issue Agent] 子任务 #5 已处理完毕", cid=99904), "Note Hook")
    assert "outbound_ledger_hit" in _skipped_reasons(), _skipped_reasons()
    assert _no_dispatch()
    _clean()
    with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_dev_bot"]):
        res = _run(_comment_payload("grape_bot", note="另一条评论", cid=99905), "Note Hook")
    assert "outbound_ledger_hit" not in _skipped_reasons(), _skipped_reasons()

def test_user_comment_no_record_passes():
    _clean()
    res = _run(_comment_payload("realuser02", note="用户真人评论，请处理", cid=99903), "Note Hook")
    reasons = _skipped_reasons()
    assert "outbound_ledger_hit" not in reasons, reasons

def test_ttl_set_hits_before_insert():
    _clean()
    with ol._TTL_LOCK:
        ol._TTL_SET[ol._ttl_key("gitcode", RK, "issue_comment", "99904")] = 9999999999.0
    assert ol.is_our_outbound("gitcode", RK, "issue_comment", "99904") is True

def test_forget_invalidates_other_process_ttl_via_tombstone():
    _clean()
    import time as _t
    key = ol._ttl_key("gitcode", RK, "issue_comment", "99906")
    with ol._TTL_LOCK:
        _exp = _t.time() + ol._TTL_SECONDS
        ol._TTL_SET[key] = _exp
    assert ol.is_our_outbound("gitcode", RK, "issue_comment", "99906") is True
    assert ol.forget_outbound("gitcode", RK, "issue_comment", "99906") == 0
    with ol._TTL_LOCK:
        ol._TTL_SET[key] = _exp
    assert ol.is_our_outbound("gitcode", RK, "issue_comment", "99906") is False

def test_issue_opened_parent_task_exempt():
    _clean()
    ol.record_outbound("gitcode", RK, "issue", "8", issue_number="8")
    res = _run(_issue_opened_payload(num=8, body="子任务说明\n\n## 父任务 #1"), "Issue Hook")
    assert "outbound_ledger_hit" not in _skipped_reasons(), _skipped_reasons()

def test_issue_opened_ledger_hit_blocks():
    _clean()
    ol.record_outbound("gitcode", RK, "issue", "9", issue_number="9")
    _run(_issue_opened_payload(num=9, body="普通 issue"), "Issue Hook")
    assert "outbound_ledger_hit" in _skipped_reasons(), _skipped_reasons()

def test_issue_opened_internal_trigger_bypasses():
    _clean()
    ol.record_outbound("gitcode", RK, "issue", "10", issue_number="10")
    p = _issue_opened_payload(num=10, body="")
    p["_grape_internal_trigger"] = True
    _run(p, "Issue Hook")
    assert "outbound_ledger_hit" not in _skipped_reasons(), _skipped_reasons()

def test_issue_edit_echo_blocked():
    _clean()
    body_sent = "编辑后的正文<!-- grape-auto-comment -->"
    ol.record_outbound("gitcode", RK, "issue_edit", "5", issue_number="5",
                       content_hash=ol.content_hash_md5(body_sent))
    payload = {
        "object_kind": "issue",
        "project": {"path_with_namespace": "test/i453led"},
        "object_attributes": {"iid": 5, "description": "编辑后的正文", "action": "update"},
        "user": {"username": "grape_bot"},
    }
    _run(payload, "Issue Hook")
    assert "outbound_ledger_hit" in _skipped_reasons(), _skipped_reasons()

def test_issue_edit_fingerprint_mismatch_allows():
    _clean()
    ol.record_outbound("gitcode", RK, "issue_edit", "5", issue_number="5",
                       content_hash=ol.content_hash_md5("我们发的版本"))
    payload = {
        "object_kind": "issue",
        "project": {"path_with_namespace": "test/i453led"},
        "object_attributes": {"iid": 5, "description": "用户自己的另一个编辑", "action": "update"},
        "user": {"username": "realuser03"},
    }
    _run(payload, "Issue Hook")
    assert "outbound_ledger_hit" not in _skipped_reasons(), _skipped_reasons()

def test_ledger_exception_allows_through():
    _clean()
    ol.record_outbound("gitcode", RK, "issue_comment", "99909", issue_number="5")
    with ol._TTL_LOCK:
        ol._TTL_SET.clear()
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM outbound_content_ledger WHERE repo_key=?", (RK,))
            db.commit()
        except Exception:
            pass
    with patch("src.kernel.outbound_ledger._ensure_table", side_effect=RuntimeError("db down")):
        res = _run(_comment_payload("grape_bot", note="x", cid=99909), "Note Hook")
    assert "outbound_ledger_hit" not in _skipped_reasons(), _skipped_reasons()

def test_marker_fallback_still_works():
    _clean()
    _run(_comment_payload("grape_bot", note="回帖<!-- grape-auto-comment -->", cid=99910), "Note Hook")
    assert "system_auto_comment" in _skipped_reasons(), _skipped_reasons()

def test_extract_event_content_id_platforms():
    assert ol.extract_event_content_id("gitcode", {"object_attributes": {"id": 123}}) == "123"
    assert ol.extract_event_content_id("github", {"comment": {"id": 456}}) == "456"
    assert ol.extract_event_content_id("github", {"comment": {"id": 456}, "object_attributes": {"id": 789}}) == "456"

def test_extract_content_id_issue_vs_comment():
    assert ol.extract_content_id({"id": 9, "number": 5}, "issue") == "5"
    assert ol.extract_content_id({"id": 9, "number": 5}, "issue_comment") == "9"

def test_content_hash_strips_marker():
    assert ol.content_hash_md5("hello<!-- grape-auto-comment -->") == ol.content_hash_md5("hello")
    assert ol.content_hash_md5("hello") != ol.content_hash_md5("world")

def test_ledger_hit_level_independent():
    _clean()
    ol.record_outbound("gitcode", RK, "issue_comment", "77701", issue_number="5")
    _run(_comment_payload("anyone", note="任意级别 token 发的", cid=77701), "Note Hook")
    assert "outbound_ledger_hit" in _skipped_reasons(), _skipped_reasons()
    assert _no_dispatch()

def test_no_id_provider_allows_through():
    _clean()
    p = _comment_payload("grape_bot", note="无 ID 平台的评论", num=5, cid=None)
    p["object_attributes"].pop("id", None)
    _run(p, "Note Hook")
    assert "outbound_ledger_hit" not in _skipped_reasons(), _skipped_reasons()
    assert ol.record_outbound("gitcode", RK, "issue_comment", "", content_hash=ol.content_hash_md5("x")) is False
    assert ol.record_outbound("gitcode", RK, "issue_close", "", issue_number="5") is True

def test_cleanup_expired_removes_old_rows():
    _clean()
    ol._ensure_table()
    with db_lock:
        c = db.cursor()
        from datetime import datetime, timedelta
        _old = (datetime.now() - timedelta(days=40)).strftime("%Y-%m-%d %H:%M:%S")
        _new = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        c.execute("INSERT INTO outbound_content_ledger "
                  "(provider, repo_key, content_type, content_id, issue_number, created_at) "
                  "VALUES ('gitcode', ?, 'issue_comment', 'old01', '1', ?)", (RK, _old))
        c.execute("INSERT INTO outbound_content_ledger "
                  "(provider, repo_key, content_type, content_id, issue_number, created_at) "
                  "VALUES ('gitcode', ?, 'issue_comment', 'new01', '2', ?)", (RK, _new))
        db.commit()
    ol._last_cleanup_day = ""
    ol._cleanup_expired()
    with db_lock:
        c = db.cursor()
        c.execute("SELECT content_id FROM outbound_content_ledger WHERE repo_key=? AND content_id IN ('old01','new01')", (RK,))
        rows = [r[0] for r in c.fetchall()]
    assert "old01" not in rows, rows
    assert "new01" in rows, rows

def test_issue_edit_ttl_not_used():
    _clean()
    with ol._TTL_LOCK:
        ol._TTL_SET[ol._ttl_key("gitcode", RK, "issue_edit", "5")] = 9999999999.0
    assert ol.is_our_outbound("gitcode", RK, "issue_edit", "5",
                              content_hash=ol.content_hash_md5("任何内容")) is False

def test_subtask_comment_ledgered():
    _clean()
    import urllib.request as _ur_req
    fake_resp = MagicMock()
    fake_resp.read.return_value = json.dumps({"id": 555001, "body": "ok"}).encode()
    fake_resp.__enter__.return_value = fake_resp
    fake_resp.__exit__.return_value = False
    with patch.object(_ur_req, "urlopen", return_value=fake_resp):
        ep._post_issue_comment_ledgered("test/i453led", "12", "### 子任务 #12 已完成", "tok",
                                                repo_key=RK)
    assert ol.is_our_outbound("gitcode", RK, "issue_comment", "555001") is True

def test_vcs_client_post_comment_ledgered():
    _clean()
    from src.domains.runtime.vcs.api_client import VcsApiClient
    client = VcsApiClient("gitcode", "tok", "test", "i453led")
    with patch.object(client, "_request", return_value={"id": 666001, "body": "c"}):
        resp = client.post_issue_comment(5, "评论内容")
    assert ol.is_our_outbound("gitcode", RK, "issue_comment", "666001") is True

def test_vcs_client_close_issue_ledgered():
    _clean()
    from src.domains.runtime.vcs.api_client import VcsApiClient
    client = VcsApiClient("gitcode", "tok", "test", "i453led")
    with patch.object(client, "_request", return_value={"number": 5, "state": "close"}), \
         patch.object(client, "get_issue", return_value={"number": 5, "title": "t"}):
        client.close_issue(5)
    assert ol.is_our_outbound("gitcode", RK, "issue_close", "5") is True

def test_vcs_client_pr_ops_ledgered():
    _clean()
    from src.domains.runtime.vcs.api_client import VcsApiClient
    client = VcsApiClient("gitcode", "tok", "test", "i453led")
    with patch.object(client, "_request", return_value={"number": 33, "id": 99}):
        client.create_pr("t", "h", "b", "body")
    assert ol.is_our_outbound("gitcode", RK, "pr", "33") is True
    with patch.object(client, "_request", return_value={"merged": True}):
        client.merge_pr(33)
    assert ol.is_our_outbound("gitcode", RK, "pr_merge", "33") is True

def test_issue_closed_and_pr_event_blocked():
    _clean()
    ol.record_outbound("gitcode", RK, "issue_close", "5", issue_number="5")
    ol.record_outbound("gitcode", RK, "pr", "33")
    _run({
        "object_kind": "issue",
        "project": {"path_with_namespace": "test/i453led"},
        "object_attributes": {"iid": 5, "action": "close"},
        "user": {"username": "grape_bot"},
    }, "Issue Hook")
    _run({
        "object_kind": "merge_request",
        "project": {"path_with_namespace": "test/i453led"},
        "object_attributes": {"iid": 33, "action": "open", "noteable_type": ""},
        "user": {"username": "grape_bot"},
    }, "Merge Request Hook")
    reasons = _skipped_reasons()
    assert "outbound_ledger_hit" in reasons, reasons

def test_issue_meta_echo_blocked():
    _clean()
    ol.record_outbound("gitcode", RK, "issue_meta", "5", issue_number="5")
    _run({
        "object_kind": "issue",
        "project": {"path_with_namespace": "test/i453led"},
        "object_attributes": {"iid": 5, "action": "update", "assignees": "grape_bot"},
        "changes": {"assignees": [{"username": "grape_bot"}]},
        "user": {"username": "grape_bot"},
    }, "Issue Hook")
    reasons = _skipped_reasons()
    assert "outbound_ledger_hit" in reasons, reasons

def test_issue_reopened_echo_blocked():
    _clean()
    ol.record_outbound("gitcode", RK, "issue_meta", "6", issue_number="6")
    _run({
        "object_kind": "issue",
        "project": {"path_with_namespace": "test/i453led"},
        "object_attributes": {"iid": 6, "action": "reopen"},
        "user": {"username": "grape_bot"},
    }, "Issue Hook")
    assert "outbound_ledger_hit" in _skipped_reasons(), _skipped_reasons()

def test_user_meta_change_allows():
    _clean()
    _run({
        "object_kind": "issue",
        "project": {"path_with_namespace": "test/i453led"},
        "object_attributes": {"iid": 7, "action": "reopen"},
        "user": {"username": "realuser04"},
    }, "Issue Hook")
    assert "outbound_ledger_hit" not in _skipped_reasons(), _skipped_reasons()

def test_update_issue_meta_and_edit_branches():
    _clean()
    from src.api import git_repo_api as gra
    import src.domains.runtime.vcs.providers as _vp
    with patch.object(gra, "_vcs_req", return_value={"number": 5, "title": "t"}), \
         patch.object(gra, "_repo_token", return_value="t"), \
         patch.object(gra, "_provider", return_value="gitcode"), \
         patch.object(_vp, "translate_inbound", return_value={}):
        gra.update_issue("test", "i453led", 5, gra.IssueUpdateBody(), user={"username": "u"}, p="gitcode")
        assert ol.is_our_outbound("gitcode", RK, "issue_meta", "5") is True
        _b = gra.IssueUpdateBody()
        _b.body = "编辑正文"
        gra.update_issue("test", "i453led", 6, _b, user={"username": "u"}, p="gitcode")
        assert ol.is_our_outbound("gitcode", RK, "issue_edit", "6",
                                  content_hash=ol.content_hash_md5("编辑正文")) is True
        assert ol.is_our_outbound("gitcode", RK, "issue_edit", "5",
                                  content_hash=ol.content_hash_md5("任意")) is False
        assert ol.is_our_outbound("gitcode", "gitcode:other/r", "issue_meta", "5") is False

def test_provider_prefix_no_cross_talk():
    _clean()
    ol.record_outbound("gitcode", RK, "issue_comment", "88801", issue_number="5")
    assert ol.is_our_outbound("github", RK, "issue_comment", "88801") is False
    assert ol.is_our_outbound("gitcode", RK, "issue_comment", "88801") is True

def test_github_clarify_comment_ledgered():
    _clean()
    from src.domains.mgmt.user import repo_manager as rm
    _gh_resp = {"id": 991001, "body": "💬 **开发者澄清**", "user": {"login": "u"}}
    with patch.object(rm, "_github_req", return_value=_gh_resp):
        from src.kernel.outbound_ledger import record_outbound, extract_content_id, content_hash_md5
        from src.kernel.repo_key import to_repo_key
        owner, rname = "test", "i453led"
        comment_body = "💬 **开发者澄清**\n\n请补充复现步骤"
        record_outbound("github", to_repo_key(f"{owner}/{rname}", "github"), "issue_comment",
                        extract_content_id(_gh_resp, "issue_comment"),
                        issue_number="5", content_hash=content_hash_md5(comment_body))
    assert ol.is_our_outbound("github", "github:test/i453led", "issue_comment", "991001") is True

def test_issue_iid_number_value_alignment():
    _clean()
    _resp = {"id": 999999, "iid": 52, "number": 52, "title": "t"}
    _cid = ol.extract_content_id(_resp, "issue")
    assert _cid == "52", _cid
    ol.record_outbound("gitcode", RK, "issue", _cid, issue_number="52")
    p = _issue_opened_payload(num=52, body="普通 issue")
    p["object_attributes"]["iid"] = 52
    p["object_attributes"]["number"] = None
    _run(p, "Issue Hook")
    assert "outbound_ledger_hit" in _skipped_reasons(), _skipped_reasons()
    assert ol.extract_content_id({"iid": 53}, "issue") == "53"

def test_multitask_patch_body_ledgered_gitcode():
    _clean()
    from src.domains.runtime import issues_center as ic
    import urllib.request as _ur_req
    fake_resp = MagicMock()
    fake_resp.__enter__.return_value.read.return_value = json.dumps({"number": 5, "body": "x"}).encode()
    with patch.object(_ur_req, "urlopen", return_value=fake_resp):
        ic._patch_issue_body("tok", "test", "i453led", 5, "正文\n\n---\n[multi-task-mode] 标记")
    _h = ol.content_hash_md5("正文\n\n---\n[multi-task-mode] 标记")
    assert ol.is_our_outbound("gitcode", RK, "issue_edit", "5", content_hash=_h) is True

def test_multitask_patch_body_ledgered_github():
    _clean()
    from src.domains.runtime import issues_center as ic
    from src.domains.mgmt.user import repo_manager as rm
    with patch.object(rm, "_github_req", return_value={"number": 6, "body": "y"}):
        ic._patch_github_issue_body("tok", "test", "i453led", 6, "正文+标记")
    _h = ol.content_hash_md5("正文+标记")
    assert ol.is_our_outbound("github", "github:test/i453led", "issue_edit", "6", content_hash=_h) is True

def test_redispatch_blocked_for_ledger_hit_event():
    _clean()
    from src.domains.runtime.routes import events as ev
    from fastapi import HTTPException
    ol.record_outbound("gitcode", RK, "issue_comment", "99921", issue_number="5")
    _payload = _comment_payload("grape_bot", note="系统代发", cid=99921)
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO events (repo_key, issue_id, event_type, status, payload, source, actor) "
                  "VALUES (?, '5', 'issue_comment', 'failed', ?, 'gitcode', 'grape_bot')",
                  (RK, json.dumps(_payload)))
        db.commit()
        c.execute("SELECT MAX(seq) FROM events")
        _seq = c.fetchone()[0]
    with patch.object(ev, "_load_event", return_value={
            "seq": _seq, "repo_key": RK, "issue_id": "5", "event_type": "issue_comment",
            "status": "failed", "payload": json.dumps(_payload), "source": "gitcode",
            "actor": "grape_bot"}), \
         patch("src.api.deps.check_repo_access", return_value=None), \
         patch.object(ev, "require_no_session_token", return_value={"username": "admin"}):
        try:
            ev.redispatch_event(_seq, user={"username": "admin"})
            raised = False
        except HTTPException as e:
            raised = (e.status_code == 409)
        assert raised, "expected 409 for ledger-hit redispatch"

def test_redispatch_blocked_for_self_loop_skipped_event():
    _clean()
    from src.domains.runtime.routes import events as ev
    from fastapi import HTTPException
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO event_skipped (repo_key, issue_id, event_type, reason, detail) "
                  "VALUES (?, '5', 'issue_comment', 'self_loop', '')", (RK,))
        db.commit()
    with patch.object(ev, "_load_event", return_value={
            "seq": 1, "repo_key": RK, "issue_id": "5", "event_type": "issue_comment",
            "status": "failed", "payload": "{}", "source": "gitcode", "actor": "grape_bot"}), \
         patch("src.api.deps.check_repo_access", return_value=None):
        try:
            ev.redispatch_event(1, user={"username": "admin"})
            raised = False
        except HTTPException as e:
            raised = (e.status_code == 409)
        assert raised, "expected 409 for self_loop-skipped redispatch"

def test_redispatch_normal_event_allows():
    _clean()
    from src.domains.runtime.routes import events as ev
    from fastapi import HTTPException
    _payload = _comment_payload("realuser05", note="用户评论", cid=99922)
    _evt = {"seq": 2, "repo_key": RK, "issue_id": "5", "event_type": "issue_comment",
            "status": "failed", "payload": json.dumps(_payload), "source": "gitcode",
            "actor": "realuser05"}
    with patch.object(ev, "_load_event", return_value=_evt), \
         patch("src.api.deps.check_repo_access", return_value=None), \
         patch("src.domains.runtime.event_store.update_event_status", return_value=None), \
         patch("src.domains.runtime.engine.service.requeue_task", side_effect=RuntimeError("stop-here")):
        try:
            ev.redispatch_event(2, user={"username": "admin"})
            blocked = False
        except HTTPException as e:
            blocked = (e.status_code == 409)
        except Exception:
            blocked = False
        assert not blocked, "normal event must not be 409-blocked"

@pytest.mark.parametrize("reason", ["outbound_ledger_hit", "self_loop", "self_loop_path_b"])
def test_redispatch_allows_internal_trigger_despite_skip_trace(reason):
    _clean()
    from src.domains.runtime.routes import events as ev
    from fastapi import HTTPException
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO event_skipped (repo_key, issue_id, event_type, reason, detail) "
                  "VALUES (?, '5', 'issue_opened', ?, '')", (RK, reason))
        db.commit()
    _payload = {
        "object_kind": "issue",
        "object_attributes": {"iid": 5, "title": "需求", "action": "open"},
        "project": {"path_with_namespace": "test/i453led"},
        "user": {"username": "realuser05"},
        "_grape_internal_trigger": True,
    }
    _evt = {"seq": 3, "repo_key": RK, "issue_id": "5", "event_type": "issue_opened",
            "status": "failed", "payload": json.dumps(_payload), "source": "gitcode",
            "actor": "realuser05"}
    with patch.object(ev, "_load_event", return_value=_evt), \
         patch("src.api.deps.check_repo_access", return_value=None), \
         patch("src.domains.runtime.event_store.update_event_status", return_value=None), \
         patch("src.domains.runtime.engine.service.requeue_task", side_effect=RuntimeError("stop-here")):
        try:
            ev.redispatch_event(3, user={"username": "admin"})
            blocked = False
        except HTTPException as e:
            blocked = (e.status_code == 409)
        except Exception:
            blocked = False
    assert not blocked, f"internal-trigger issue_opened must not be blocked by {reason} trace"

def test_redispatch_blocked_for_non_internal_issue_opened_skip_trace():
    _clean()
    from src.domains.runtime.routes import events as ev
    from fastapi import HTTPException
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO event_skipped (repo_key, issue_id, event_type, reason, detail) "
                  "VALUES (?, '5', 'issue_opened', 'outbound_ledger_hit', '')", (RK,))
        db.commit()
    _payload = {
        "object_kind": "issue",
        "object_attributes": {"iid": 5, "title": "需求", "action": "open"},
        "project": {"path_with_namespace": "test/i453led"},
        "user": {"username": "grape_bot"},
    }
    _evt = {"seq": 4, "repo_key": RK, "issue_id": "5", "event_type": "issue_opened",
            "status": "failed", "payload": json.dumps(_payload), "source": "gitcode",
            "actor": "grape_bot"}
    with patch.object(ev, "_load_event", return_value=_evt), \
         patch("src.api.deps.check_repo_access", return_value=None):
        try:
            ev.redispatch_event(4, user={"username": "admin"})
            raised = False
        except HTTPException as e:
            raised = (e.status_code == 409)
        assert raised, "non-internal issue_opened with skip trace must stay blocked"

def _gh_comment_payload(cid: int, body="github comment", num=5, login="ghuser"):
    return {
        "action": "created",
        "issue": {"number": num, "title": "t"},
        "comment": {"id": cid, "body": body, "user": {"login": login}},
        "repository": {"full_name": "test/i453gh"},
        "sender": {"login": login},
    }

def test_github_payload_flow_ledger_hit():
    _clean()
    RK_GH = "github:test/i453gh"
    ol.record_outbound("github", RK_GH, "issue_comment", "6362291824", issue_number="5")
    raw = json.dumps(_gh_comment_payload(6362291824)).encode()
    headers = {"X-GitHub-Event": "issue_comment"}
    res = ep.run_pipeline(raw, headers, account="test/i453gh", repo_key_override="github:test/i453gh")
    with db_lock:
        c = db.cursor()
        c.execute("SELECT reason FROM event_skipped WHERE repo_key=? ORDER BY id DESC LIMIT 3", (RK_GH,))
        reasons = [r[0] for r in c.fetchall()]
    assert "outbound_ledger_hit" in reasons, reasons

def test_github_payload_flow_user_allows():
    _clean()
    RK_GH = "github:test/i453gh"
    raw = json.dumps(_gh_comment_payload(6362291825, login="realuser")).encode()
    headers = {"X-GitHub-Event": "issue_comment"}
    ep.run_pipeline(raw, headers, account="test/i453gh", repo_key_override="github:test/i453gh")
    with db_lock:
        c = db.cursor()
        c.execute("SELECT reason FROM event_skipped WHERE repo_key=? AND reason='outbound_ledger_hit' LIMIT 1", (RK_GH,))
        assert c.fetchone() is None

def test_confirm_done_close_echo_blocked():
    _clean()
    from src.domains.runtime.vcs.api_client import VcsApiClient
    client = VcsApiClient("gitcode", "tok", "test", "i453led")
    with patch.object(client, "_request", return_value={"number": 9, "state": "close"}), \
         patch.object(client, "get_issue", return_value={"number": 9, "state": "open", "title": "t"}):
        client.close_issue(9)
    _run({
        "object_kind": "issue",
        "project": {"path_with_namespace": "test/i453led"},
        "object_attributes": {"iid": 9, "action": "close"},
        "user": {"username": "grape_bot"},
    }, "Issue Hook")
    assert "outbound_ledger_hit" in _skipped_reasons(), _skipped_reasons()

def test_user_manual_close_allows():
    _clean()
    _run({
        "object_kind": "issue",
        "project": {"path_with_namespace": "test/i453led"},
        "object_attributes": {"iid": 10, "action": "close"},
        "user": {"username": "realuser06"},
    }, "Issue Hook")
    assert "outbound_ledger_hit" not in _skipped_reasons(), _skipped_reasons()

def test_bot_pr_opened_exempt_from_ledger():
    _clean()
    ol.record_outbound("gitcode", RK, "pr", "33")
    with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]):
        _run({
            "object_kind": "merge_request",
            "project": {"path_with_namespace": "test/i453led"},
            "object_attributes": {"iid": 33, "action": "open"},
            "user": {"username": "grape_bot"},
        }, "Merge Request Hook")
    assert "outbound_ledger_hit" not in _skipped_reasons(), _skipped_reasons()

def test_human_author_pr_opened_ledger_hit_allows_review():
    _clean()
    ol.record_outbound("gitcode", RK, "pr", "34")
    _run({
        "object_kind": "merge_request",
        "project": {"path_with_namespace": "test/i453led"},
        "object_attributes": {"iid": 34, "action": "open"},
        "user": {"username": "realuser07"},
    }, "Merge Request Hook")
    assert "outbound_ledger_hit" not in _skipped_reasons(), _skipped_reasons()

def test_update_pull_and_merge_pull_gateway_ledgered():
    _clean()
    from src.api import git_repo_api as gra
    import src.domains.runtime.vcs.providers as _vp
    _pu = gra.PRUpdateBody()
    _pu.body = "更新后的 PR 描述"
    with patch.object(gra, "_vcs_req", return_value={"number": 21}), \
         patch.object(gra, "_repo_token", return_value="t"), \
         patch.object(gra, "_provider", return_value="gitcode"), \
         patch.object(_vp, "translate_inbound", return_value={}):
        gra.update_pull("test", "i453led", 21, _pu, user={"username": "u"}, p="gitcode")
    assert ol.is_our_outbound("gitcode", RK, "pr", "21") is True
    with patch.object(gra, "_vcs_req", return_value={"merged": True}), \
         patch.object(gra, "_repo_token", return_value="t"), \
         patch.object(gra, "_provider", return_value="gitcode"):
        gra.merge_pull("test", "i453led", 21, user={"username": "u"}, p="gitcode")
    assert ol.is_our_outbound("gitcode", RK, "pr_merge", "21") is True

def test_user_pr_opened_allows_flow():
    _clean()
    with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]):
        _run({
            "object_kind": "merge_request",
            "project": {"path_with_namespace": "test/i453led"},
            "object_attributes": {"iid": 41, "action": "open"},
            "user": {"username": "realuser08"},
        }, "Merge Request Hook")
    reasons = _skipped_reasons()
    assert "outbound_ledger_hit" not in reasons, reasons
    assert "self_loop" not in reasons, reasons

def test_agent_update_pr_echo_blocked():
    _clean()
    ol.record_outbound("gitcode", RK, "pr", "51")
    assert ol.is_our_outbound("gitcode", RK, "pr", "51") is True
    assert ol.is_our_outbound("gitcode", RK, "pr", "52") is False

def test_subtask_comment_parent_issue_echo_blocked():
    _clean()
    from unittest.mock import MagicMock
    import urllib.request as _ur_req
    fake_resp = MagicMock()
    fake_resp.read.return_value = json.dumps({"id": 777001}).encode()
    fake_resp.__enter__.return_value = fake_resp
    fake_resp.__exit__.return_value = False
    with patch.object(_ur_req, "urlopen", return_value=fake_resp):
        ep._post_issue_comment_ledgered("test/i453led", "12", "### 子任务 #12 已完成", "tok",
                                                repo_key=RK)
    _run(_comment_payload("grape_bot", note="### 子任务 #12 已完成", num=12, cid=777001), "Note Hook")
    assert "outbound_ledger_hit" in _skipped_reasons(), _skipped_reasons()

def test_pr_update_with_commit_flows_to_qa_review():
    _clean()
    ol.record_outbound("gitcode", RK, "pr", "61")
    with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]):
        _run({
            "object_kind": "merge_request",
            "project": {"path_with_namespace": "test/i453led"},
            "object_attributes": {"iid": 61, "action": "update", "oldrev": "abc"},
            "commits": [{"id": "def"}],
            "user": {"username": "grape_bot"},
        }, "Merge Request Hook")
    assert "outbound_ledger_hit" not in _skipped_reasons(), _skipped_reasons()

def test_pr_update_text_only_edit_blocked():
    _clean()
    ol.record_outbound("gitcode", RK, "pr", "62")
    with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]):
        _run({
            "object_kind": "merge_request",
            "project": {"path_with_namespace": "test/i453led"},
            "object_attributes": {"iid": 62, "action": "update"},
            "user": {"username": "grape_bot"},
        }, "Merge Request Hook")
    reasons = _skipped_reasons()
    assert "outbound_ledger_hit" in reasons, reasons

def test_pr_update_user_text_edit_allows():
    _clean()
    with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]):
        _run({
            "object_kind": "merge_request",
            "project": {"path_with_namespace": "test/i453led"},
            "object_attributes": {"iid": 63, "action": "update"},
            "user": {"username": "realuser10"},
        }, "Merge Request Hook")
    assert "outbound_ledger_hit" not in _skipped_reasons(), _skipped_reasons()

def test_bot_command_comment_not_executed():
    _clean()
    _executed = []
    import src.domains.runtime.issues_center as ic
    with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]), \
         patch.object(ic, "confirm_issue_done", side_effect=lambda *a, **k: _executed.append(a)):
        _run(_comment_payload("grape_bot", note="确认完成", num=15, cid=99931), "Note Hook")
    assert _executed == [], "bot 评论不得执行 confirm_issue_done"

def test_bot_command_echo_quoted_not_executed():
    _clean()
    _executed = []
    import src.domains.runtime.issues_center as ic
    with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]), \
         patch.object(ic, "cancel_issue_task", side_effect=lambda *a, **k: _executed.append(a)):
        _run(_comment_payload("grape_bot", note="> 用户说：/cancel\n好的我来处理", num=16, cid=99932), "Note Hook")
    assert _executed == [], "引用回声不得执行 cancel_issue_task"

def test_user_command_comment_executed():
    _clean()
    _executed = []
    import src.domains.runtime.issues_center as ic
    with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]), \
         patch.object(ic, "confirm_issue_done", side_effect=lambda *a, **k: _executed.append(a)):
        _run(_comment_payload("realuser11", note="/done", num=17, cid=99933), "Note Hook")
    assert len(_executed) == 1, "用户指令必须执行一次"

def test_pr_updated_real_event_name_blocked():
    _clean()
    ol.record_outbound("gitcode", RK, "pr", "71")
    with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]):
        _run({
            "object_kind": "merge_request",
            "project": {"path_with_namespace": "test/i453led"},
            "object_attributes": {"iid": 71, "action": "update"},
            "user": {"username": "realuser12"},
        }, "Merge Request Hook")
    assert "outbound_ledger_hit" in _skipped_reasons(), _skipped_reasons()

def test_redispatch_event_type_scoped():
    _clean()
    from src.domains.runtime.routes import events as ev
    from fastapi import HTTPException
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO event_skipped (repo_key, issue_id, event_type, reason, detail) "
                  "VALUES (?, '5', 'issue_comment', 'self_loop', '')", (RK,))
        db.commit()
    _evt = {"seq": 3, "repo_key": RK, "issue_id": "5", "event_type": "issue_updated",
            "status": "failed", "payload": "{}", "source": "gitcode", "actor": "realuser"}
    with patch.object(ev, "_load_event", return_value=_evt), \
         patch("src.api.deps.check_repo_access", return_value=None), \
         patch("src.domains.runtime.event_store.update_event_status", return_value=None), \
         patch("src.domains.runtime.engine.service.requeue_task", side_effect=RuntimeError("stop-here")), \
         patch("src.domains.runtime.pipeline.event_pipeline.run_pipeline", return_value={"seq": 9, "ok": True}):
        try:
            ev.redispatch_event(3, user={"username": "admin"})
            blocked = False
        except HTTPException as e:
            blocked = ("自循环" in str(e.detail) or "代发" in str(e.detail))
        except Exception:
            blocked = False
        assert not blocked, "同 issue 不同类型事件的重派不得被历史 bot 留痕封禁"

def test_github_create_task_triggers_pipeline():
    import src.domains.runtime.issues_center as ic
    _called = []
    with patch.object(ic, "_create_issue_unified", return_value={"number": 77}), \
         patch.object(ic, "_find_open_issue_by_title", return_value=None), \
         patch.object(ep, "run_pipeline",
               side_effect=lambda *a, **k: _called.append(k.get("repo_key_override") or "x") or {"seq": 1}), \
         patch("src.api.deps.check_repo_access"), \
         patch.object(ic, "ensure_issue_task", return_value=99), \
         patch.object(ic, "_ensure_task_conversation", return_value=""), \
         patch.object(ic, "_attach_list", return_value=[]), \
         patch("src.domains.runtime.vcs.human_token.refresh_user_token", return_value=None):
        from src.domains.runtime.issues_center import TaskCreateBody
        _b = TaskCreateBody(repo_key="github:test/i453gh", title="测试需求", description="测试描述")
        import asyncio
        try:
            asyncio.run(ic.create_task_via_issue(_b, {"username": "u", "id": 1, "auth_type": "internal", "token": "test_preauth_token"}))
        except Exception:
            pass
    assert any("test/i453gh" in str(c) for c in _called), f"GitHub 建单必须同步触发 pipeline: {_called}"

def test_subtask_completion_real_chain_ledgered():
    _clean()
    import urllib.request as _ur_req
    fake_resp = MagicMock()
    fake_resp.read.return_value = json.dumps({"id": 666001}).encode()
    fake_resp.__enter__.return_value = fake_resp
    fake_resp.__exit__.return_value = False
    with patch.object(_ur_req, "urlopen", return_value=fake_resp):
        ep._post_subtask_completion_to_parent("test/i453led", "12", "5", "conclusion: 完成", "tok",
                                              repo_key=RK)
    assert ol.is_our_outbound("gitcode", RK, "issue_comment", "666001") is True

def test_all_subtasks_done_real_chain_ledgered():
    _clean()
    import urllib.request as _ur_req
    fake_resp = MagicMock()
    fake_resp.read.return_value = json.dumps({"id": 666002}).encode()
    fake_resp.__enter__.return_value = fake_resp
    fake_resp.__exit__.return_value = False
    with patch.object(_ur_req, "urlopen", return_value=fake_resp):
        ep._post_all_subtasks_done("test/i453led", "5", [{"issue_id": "12", "stage": "done"}], "tok",
                                   repo_key=RK)
    assert ol.is_our_outbound("gitcode", RK, "issue_comment", "666002") is True

def test_pr_result_comment_real_chain_ledgered():
    _clean()
    import urllib.request as _ur_req
    fake_resp = MagicMock()
    fake_resp.read.return_value = json.dumps({"id": 666003}).encode()
    fake_resp.__enter__.return_value = fake_resp
    fake_resp.__exit__.return_value = False
    with patch.object(_ur_req, "urlopen", return_value=fake_resp):
        ep._post_result_to_pr("test/i453led", "33", "conclusion: 审查通过", "tok", "qa",
                              repo_key=RK, agent_result=False)
    assert ol.is_our_outbound("gitcode", RK, "issue_comment", "666003") is True

def test_gateway_pr_comment_ledgered():
    _clean()
    from src.api import git_repo_api as gra
    with patch.object(gra, "_vcs_req", return_value={"id": 777001}), \
         patch.object(gra, "_repo_token", return_value="t"), \
         patch.object(gra, "_provider", return_value="gitcode"):
        gra.create_pull_comment("test", "i453led", 40, gra.CommentBody(body="PR 评论内容"),
                                user={"username": "u"}, p="gitcode")
    assert ol.is_our_outbound("gitcode", RK, "issue_comment", "777001") is True

def test_gateway_create_pull_ledgered():
    _clean()
    from src.api import git_repo_api as gra
    import src.domains.runtime.vcs.providers as _vp
    _pb = gra.PRCreateBody()
    _pb.title = "外部建 PR"
    _pb.body = "PR 描述"
    with patch.object(gra, "_vcs_req", return_value={"number": 40}), \
         patch.object(gra, "_repo_token", return_value="t"), \
         patch.object(gra, "_provider", return_value="gitcode"), \
         patch.object(_vp, "translate_inbound", return_value={}):
        gra.create_pull("test", "i453led", _pb, user={"username": "u"}, p="gitcode")
    assert ol.is_our_outbound("gitcode", RK, "pr", "40") is True

def test_gateway_create_pull_bot_exempt():
    _clean()
    ol.record_outbound("gitcode", RK, "pr", "41")
    with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]):
        _run({
            "object_kind": "merge_request",
            "project": {"path_with_namespace": "test/i453led"},
            "object_attributes": {"iid": 41, "action": "open"},
            "user": {"username": "grape_bot"},
        }, "Merge Request Hook")
    assert "outbound_ledger_hit" not in _skipped_reasons(), _skipped_reasons()

def test_gateway_pr_write_idempotent_on_missing_id():
    _clean()
    from src.api import git_repo_api as gra
    import src.domains.runtime.vcs.providers as _vp
    _pb = gra.PRCreateBody()
    _pb.title = "无 ID 响应"
    with patch.object(gra, "_vcs_req", return_value={"html_url": "x"}), \
         patch.object(gra, "_repo_token", return_value="t"), \
         patch.object(gra, "_provider", return_value="gitcode"), \
         patch.object(_vp, "translate_inbound", return_value={}):
        _resp = gra.create_pull("test", "i453led", _pb, user={"username": "u"}, p="gitcode")
    assert _resp == {"html_url": "x"}, "端点返回值不得被入账逻辑改变"
    from fastapi import HTTPException
    with patch.object(gra, "_vcs_req", return_value={"message": "created"}), \
         patch.object(gra, "_repo_token", return_value="t"), \
         patch.object(gra, "_provider", return_value="gitcode"):
        with pytest.raises(HTTPException) as _ei:
            gra.create_pull_comment("test", "i453led", 40, gra.CommentBody(body="y"),
                                    user={"username": "u"}, p="gitcode")
    assert _ei.value.status_code == 502

def test_redispatch_ledger_hit_trail_blocks_after_retention():
    _clean()
    from src.domains.runtime.routes import events as ev
    from fastapi import HTTPException
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO event_skipped (repo_key, issue_id, event_type, reason, detail) "
                  "VALUES (?, '#5', 'issue_comment', 'outbound_ledger_hit', '')", (RK,))
        db.commit()
    _payload = _comment_payload("realuser01", note="agent 代发回声", cid=99902)
    with patch.object(ev, "_load_event", return_value={
            "seq": 3, "repo_key": RK, "issue_id": "#5", "event_type": "issue_comment",
            "status": "failed", "payload": json.dumps(_payload), "source": "gitcode",
            "actor": "realuser01"}), \
         patch("src.api.deps.check_repo_access", return_value=None), \
         patch.object(ev, "require_no_session_token", return_value={"username": "admin"}):
        try:
            ev.redispatch_event(3, user={"username": "admin"})
            raised = False
        except HTTPException as e:
            raised = (e.status_code == 409 and "outbound_ledger_hit" in str(e.detail))
        assert raised, "expected 409 via permanent ledger_hit trail after retention expiry"

def test_ensure_table_once_per_connection():
    import src.kernel.session_manager as _sm
    ol._TABLE_READY_CONN = None
    ol._ensure_table()
    assert ol._TABLE_READY_CONN is _sm.db, "首次调用应绑定当前连接"
    ol._ensure_table()
    assert ol._TABLE_READY_CONN is _sm.db
    ol._TABLE_READY_CONN = None
    ol._ensure_table()
    assert ol._TABLE_READY_CONN is _sm.db, "新连接上应重建并重新绑定标记"
    _clean()
    ol.record_outbound("gitcode", RK, "issue_comment", "888001", issue_number="5")
    assert ol.is_our_outbound("gitcode", RK, "issue_comment", "888001") is True

def _seed_ledger_row(content_type, cid, minutes_ago):
    import datetime as _dt
    from src.kernel.session_manager import db as _db, db_lock as _dl
    _ts = (_dt.datetime.now() - _dt.timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")
    with _dl:
        c = _db.cursor()
        c.execute("INSERT INTO outbound_content_ledger (provider, repo_key, content_type, "
                  "content_id, issue_number, created_at) VALUES ('gitcode', ?, ?, ?, ?, ?)",
                  (RK, content_type, cid, cid, _ts))
        _db.commit()

def test_issue_close_recent_hit_blocks():
    _clean()
    _seed_ledger_row("issue_close", "301", minutes_ago=2)
    with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]):
        _run({
            "object_kind": "issue",
            "project": {"path_with_namespace": "test/i453led"},
            "object_attributes": {"iid": 301, "action": "close"},
            "user": {"username": "realuser01"},
        }, "Issue Hook")
    assert "outbound_ledger_hit" in _skipped_reasons(), _skipped_reasons()

def test_issue_meta_recent_hit_blocks():
    _clean()
    _seed_ledger_row("issue_meta", "302", minutes_ago=2)
    with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]):
        _run({
            "object_kind": "issue",
            "project": {"path_with_namespace": "test/i453led"},
            "object_attributes": {"iid": 302, "action": "update"},
            "changes": {"assignees": {"current": [{"login": "realuser01"}]}},
            "user": {"username": "realuser01"},
        }, "Issue Hook")
    assert "outbound_ledger_hit" in _skipped_reasons(), _skipped_reasons()

def test_issue_close_stale_record_allows_user():
    _clean()
    _seed_ledger_row("issue_close", "303", minutes_ago=31)
    with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]):
        _run({
            "object_kind": "issue",
            "project": {"path_with_namespace": "test/i453led"},
            "object_attributes": {"iid": 303, "action": "close"},
            "user": {"username": "realuser01"},
        }, "Issue Hook")
    assert "outbound_ledger_hit" not in _skipped_reasons(), _skipped_reasons()

def test_issue_meta_stale_record_allows_user():
    _clean()
    _seed_ledger_row("issue_meta", "304", minutes_ago=31)
    with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]):
        _run({
            "object_kind": "issue",
            "project": {"path_with_namespace": "test/i453led"},
            "object_attributes": {"iid": 304, "action": "reopen"},
            "user": {"username": "realuser01"},
        }, "Issue Hook")
    assert "outbound_ledger_hit" not in _skipped_reasons(), _skipped_reasons()

def test_issue_close_window_boundary():
    _clean()
    _seed_ledger_row("issue_close", "305", minutes_ago=29)
    assert ol.is_our_outbound("gitcode", RK, "issue_close", "305") is True
    _clean()
    _seed_ledger_row("issue_close", "306", minutes_ago=31)
    assert ol.is_our_outbound("gitcode", RK, "issue_close", "306") is False

from src import outbound_ledger as ol
