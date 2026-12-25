
import json

import sys

import threading

from unittest.mock import patch

import pytest

import sys as _sys

import sqlite3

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
    import src.kernel.session_manager as _sm
    import src.api.db_setup as _dbs
    _conn = sqlite3.connect(":memory:", check_same_thread=False)
    _lock = threading.RLock()
    for _name in _PATCH_DB_MODULES:
        _mod = _sys.modules.get(_name)
        if _mod is None:
            continue
        monkeypatch.setattr(_mod, "db", _conn, raising=False)
        monkeypatch.setattr(_mod, "db_lock", _lock, raising=False)
    _dbs.init_database()
    yield
    try:
        from src.domains.runtime.pipeline.event_pipeline import wait_pi_refresh_drain
        wait_pi_refresh_drain(timeout=35.0)
    except Exception:
        pass
    _conn.close()

from src.domains.runtime.pipeline import event_pipeline as ep

from src.kernel import outbound_ledger as ol

RK = "gitcode:test/rsum"

_clean_sql = [
    "DELETE FROM events WHERE repo_key LIKE 'gitcode:test/rsum%'",
    "DELETE FROM event_skipped WHERE repo_key LIKE 'gitcode:test/rsum%'",
    "DELETE FROM event_active_guard WHERE repo_key LIKE 'gitcode:test/rsum%'",
    "DELETE FROM issue_state WHERE repo_key LIKE 'gitcode:test/rsum%'",
    "DELETE FROM issue WHERE repo_key LIKE 'gitcode:test/rsum%'",
    "DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test/rsum%'",
    "DELETE FROM outbound_content_ledger WHERE repo_key LIKE 'gitcode:test/rsum%'",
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

def _run(payload: dict, header="Note Hook"):
    raw = json.dumps(payload).encode()
    headers = {"X-GitCode-Event": header}
    return ep.run_pipeline(raw, headers, account="test/rsum", repo_key_override="test/rsum")

def _seed_issue(status="awaiting_input", num=8):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (RK, num))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, task_description, status) "
            "VALUES (?,?,?,?,?,?,?)",
            (2, "realuser", RK, num, "需求标题", "desc", status))
        c.execute(
            "INSERT INTO issue_state (repo_key, issue_id, stage, owner_agent) VALUES (?,?,?,?)",
            (RK, f"#{num}", "vod", "vod"))
        db.commit()

def _issue_status(num=8):
    with db_lock:
        r = db.cursor().execute(
            "SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
            (RK, num)).fetchone()
        return r[0] if r else None

def _issue_stage(num=8):
    with db_lock:
        r = db.cursor().execute(
            "SELECT stage FROM issue WHERE repo_key=? AND issue_number=?",
            (RK, num)).fetchone()
        return r[0] if r else None

def _set_issue_stage(num=8, stage="pending_review", owner="issue"):
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE issue SET stage=?, owner_agent=? WHERE repo_key=? AND issue_number=?",
                  (stage, owner, RK, num))
        db.commit()

def _skipped_reasons():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT reason FROM event_skipped WHERE repo_key=? ORDER BY rowid DESC LIMIT 5", (RK,))
        return [r[0] for r in c.fetchall()]

def _comment_payload_noteable(username="realuser", note="回答问题", num=8, cid=90001):
    return {
        "object_kind": "note",
        "project": {"path_with_namespace": "test/rsum"},
        "object_attributes": {"noteable_type": "Issue", "noteable_iid": num, "note": note, "id": cid},
        "user": {"username": username},
    }

def test_qa01_noteable_iid_resume_awaiting():
    _clean()
    _seed_issue(status="awaiting_input")
    _run(_comment_payload_noteable())
    assert _issue_status() == "processing", _issue_status()
    assert "outbound_ledger_hit" not in _skipped_reasons(), _skipped_reasons()

def test_qa02_ledger_hit_resume_supersedes():
    _clean()
    _seed_issue(status="awaiting_input")
    ol.record_outbound("gitcode", RK, "issue_comment", "90001", issue_number="8")
    _run(_comment_payload_noteable(cid=90001))
    assert _issue_status() == "processing", _issue_status()
    assert "outbound_ledger_hit" not in _skipped_reasons(), _skipped_reasons()

def test_qa03_pending_review_comment_preserves_review():
    _clean()
    _seed_issue(status="pending_review")
    ol.record_outbound("gitcode", RK, "issue_comment", "90003", issue_number="8")
    _run(_comment_payload_noteable(cid=90003))
    assert _issue_status() == "pending_review", _issue_status()

def test_qa04_bot_self_post_still_ledger_blocked():
    _clean()
    _seed_issue(status="processing")
    ol.record_outbound("gitcode", RK, "issue_comment", "90004", issue_number="8")
    _run(_comment_payload_noteable(username="grape_bot", cid=90004))
    assert "outbound_ledger_hit" in _skipped_reasons(), _skipped_reasons()

def test_qa07_done_command_via_noteable_iid():
    _clean()
    _seed_issue(status="processing")
    _run(_comment_payload_noteable(note="/done"))
    assert _issue_status() == "completed", _issue_status()
    assert "user_confirm_done" in _skipped_reasons(), _skipped_reasons()

def test_qa08_done_command_pending_review_converges():
    _clean()
    _seed_issue(status="pending_review")
    _set_issue_stage(stage="pending_review")
    _run(_comment_payload_noteable(note="/done"))
    assert _issue_status() == "completed", _issue_status()
    assert _issue_stage() == "done", _issue_stage()

def test_qa09_done_command_noop_keeps_stage():
    _clean()
    _seed_issue(status="completed")
    _set_issue_stage(stage="pending_review")
    _run(_comment_payload_noteable(note="/done"))
    assert _issue_status() == "completed", _issue_status()
    assert _issue_stage() == "pending_review", _issue_stage()

def test_ledger_still_blocks_when_not_waiting():
    _clean()
    _seed_issue(status="processing")
    ol.record_outbound("gitcode", RK, "issue_comment", "90005", issue_number="8")
    _run(_comment_payload_noteable(cid=90005))
    assert "outbound_ledger_hit" in _skipped_reasons(), _skipped_reasons()

def _post_comment_via_git_repo(agent_type: str, body: str = "测试评论", num: int = 8,
                               monkeypatch=None, gitcode_calls=None) -> int:
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.deps import get_current_user_or_api_key
    import src.api.git_repo_api as grapi

    _uid = 2
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": _uid, "username": "realuser", "auth_type": "session_token",
        "agent_type": agent_type, "user_id": 0, "session_key": "s1",
        "repo_key": "gitcode:test/rsum"}

    def _fake_req(method, url, token="", body=None):
        return {"id": 90099, "ok": True}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: "bot_tok")
    monkeypatch.setattr("src.api.deps.get_user_token_with_refresh", lambda *a, **k: "user_tok")

    client = TestClient(app)
    try:
        r = client.post("/api/git-repo/test/rsum/issues/{0}/comments".format(num),
                        json={"body": body})
        assert r.status_code == 200, r.text
    finally:
        app.dependency_overrides.clear()
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT COUNT(*) FROM outbound_content_ledger "
            "WHERE repo_key=? AND content_type='issue_comment' AND content_id='90099'",
            (RK,)).fetchone()[0]

def test_qa05_chat_relay_not_ledgered(monkeypatch):
    _clean()
    n = _post_comment_via_git_repo("chat", body="用户澄清回复", monkeypatch=monkeypatch)
    assert n == 0, n

def test_qa06_devops_agent_still_ledgered(monkeypatch):
    _clean()
    n = _post_comment_via_git_repo("vod", body="系统回帖", monkeypatch=monkeypatch)
    assert n == 1, n

from src import outbound_ledger as ol
