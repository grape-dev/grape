import asyncio
import json
import sqlite3
import sys
import threading
from contextlib import contextmanager
from unittest.mock import patch

import pytest

_PATCH_DB_MODULES = (
    "src.kernel.session_manager", "src.domains.runtime.event_store",
    "src.domains.runtime.pipeline.event_pipeline", "src.domains.mgmt.user.db",
    "src.api.session_store", "src.domains.runtime.issues_center",
    "src.api.db_setup", "src.domains.runtime.routes.events",
    "src.api.token_resolver",
)

RK = "gitcode:test/issue7465-resume"
NUM = 746501


@pytest.fixture(autouse=True)
def _mock_db(monkeypatch):
    import src.kernel.session_manager as _sm
    import src.api.db_setup as _dbs
    from src.domains.runtime import db_read as _db_read
    _conn = sqlite3.connect(":memory:", check_same_thread=False)
    _lock = threading.RLock()
    for _name in _PATCH_DB_MODULES:
        _mod = sys.modules.get(_name)
        if _mod is None:
            continue
        monkeypatch.setattr(_mod, "db", _conn, raising=False)
        monkeypatch.setattr(_mod, "db_lock", _lock, raising=False)

    @contextmanager
    def _mock_runtime_read(_proxy):
        yield _conn.cursor()

    monkeypatch.setattr(_db_read, "runtime_read", _mock_runtime_read)
    _dbs.init_database()
    monkeypatch.setattr("src.domains.mgmt.public.get_org_id_by_repo_key",
                        lambda *_a, **_k: 0, raising=False)
    _cols = [r[1] for r in _conn.execute("PRAGMA table_info(events)").fetchall()]
    if "org_id" not in _cols:
        _conn.execute("ALTER TABLE events ADD COLUMN org_id INTEGER DEFAULT 0")
        _conn.commit()
    from src.kernel import outbound_ledger as _ol
    _ol._ensure_table()
    yield _conn
    try:
        from src.domains.runtime.pipeline.event_pipeline import wait_pi_refresh_drain
        wait_pi_refresh_drain(timeout=35.0)
    except Exception:
        pass
    _conn.close()


def _seed(conn, status, stage, owner):
    with conn:
        conn.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (RK, NUM))
        conn.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, stage, owner_agent) VALUES (?,?,?,?,?,?,?,?,?)",
            (1, "u", RK, NUM, "resume done-stage", "desc", status, stage, owner))


def _state(conn):
    row = conn.execute(
        "SELECT status, stage, owner_agent FROM issue WHERE repo_key=? AND issue_number=?",
        (RK, NUM)).fetchone()
    return row


def _comment_payload(note="补充信息", cid=90101):
    return {
        "object_kind": "note",
        "project": {"path_with_namespace": "test/issue7465-resume"},
        "object_attributes": {
            "noteable_type": "Issue", "noteable_iid": NUM, "note": note, "id": cid},
        "user": {"username": "realuser"},
    }


def test_comment_reply_resumes_done_stage_to_owner_stage(_mock_db):
    from src.domains.runtime.pipeline import event_pipeline as ep
    _seed(_mock_db, "awaiting_input", "done", "coding")
    with patch.object(ep, "_stage_admit_2", lambda state: (ep._PIPELINE_STOP, state)):
        ep.run_pipeline(json.dumps(_comment_payload()).encode(),
                        {"X-GitCode-Event": "Note Hook"},
                        account="test/issue7465-resume",
                        repo_key_override="test/issue7465-resume")
    assert _state(_mock_db) == ("processing", "coding", "coding")


def test_clarify_resume_falls_back_done_stage(_mock_db):
    from src.domains.runtime.routes.issues import clarify_issue
    from src.domains.runtime.vcs.api_client import VcsApiClient
    _seed(_mock_db, "pending_review", "done", "coding")
    with patch("src.domains.runtime.issues_center._get_task_issue_info",
               return_value=(RK, NUM, "conv1")), \
         patch("src.domains.runtime.vcs.human_token.write_tokens",
               return_value=[("bot_tok", "bot")]), \
         patch.object(VcsApiClient, "post_issue_comment", return_value={"id": 1}), \
         patch("src.kernel.session_manager.add_message"), \
         patch("src.domains.runtime.a2a_dispatch.dispatch_issue_continuation",
               return_value={"status": "dispatched", "dispatched": True,
                             "queued": False, "failed": False,
                             "event_seq": 171567, "task_id": "t_new",
                             "reason": "", "error": ""}):
        out = asyncio.run(clarify_issue(
            1, type("B", (), {"message": "继续"})(),
            user={"id": 1, "username": "realuser"}))
    assert out["ok"] is True
    assert _state(_mock_db) == ("processing", "coding", "coding")
