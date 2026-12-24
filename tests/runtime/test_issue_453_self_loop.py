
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
        wait_pi_refresh_drain(timeout=35.0)
    except Exception:
        pass
    _conn.close()

from src.domains.runtime.pipeline import event_pipeline as ep

RK = "gitcode:test/i453"

_clean_sql = [
    "DELETE FROM events WHERE repo_key LIKE 'gitcode:test/i453%'",
    "DELETE FROM event_skipped WHERE repo_key LIKE 'gitcode:test/i453%'",
    "DELETE FROM event_active_guard WHERE repo_key LIKE 'gitcode:test/i453%'",
    "DELETE FROM issue_state WHERE repo_key LIKE 'gitcode:test/i453%'",
    "DELETE FROM issue WHERE repo_key LIKE 'gitcode:test/i453%'",
    "DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test/i453%'",
]

def _clean():
    with db_lock:
        c = db.cursor()
        for sql in _clean_sql:
            c.execute(sql)
        db.commit()

def _run(payload: dict, header: str):
    raw = json.dumps(payload).encode()
    headers = {"X-GitCode-Event": header}
    return ep.run_pipeline(raw, headers, account="test/i453", repo_key_override="test/i453")

def _issue_comment_payload(username: str, note="代码已合入，回归通过", num=5):
    return {
        "object_kind": "note",
        "project": {"path_with_namespace": "test/i453"},
        "object_attributes": {"noteable_type": "Issue", "iid": num, "note": note},
        "issue": {"iid": num, "number": num},
        "user": {"username": username},
    }

def _pr_comment_payload(username: str, note="PR 评论", num=7):
    return {
        "object_kind": "note",
        "project": {"path_with_namespace": "test/i453"},
        "object_attributes": {"noteable_type": "MergeRequest", "iid": num, "note": note},
        "user": {"username": username},
    }

def _issue_opened_payload(username: str, description="普通需求"):
    return {
        "object_kind": "issue",
        "project": {"path_with_namespace": "test/i453"},
        "object_attributes": {"id": 9, "iid": 9, "title": "T", "action": "open",
                              "description": description},
        "user": {"username": username},
    }

def _skipped_rows(reason=None):
    with db_lock:
        c = db.cursor()
        if reason:
            c.execute("SELECT COUNT(*) FROM event_skipped WHERE repo_key=? AND reason=?",
                      (RK, reason))
        else:
            c.execute("SELECT COUNT(*) FROM event_skipped WHERE repo_key=?", (RK,))
        return c.fetchone()[0]

def _session_level_result():
    from src.kernel.token_resolver import TokenResult
    return TokenResult(token="SESSION_PAT", level="session",
                       provider=MagicMock(), repo_key=RK)

class TestS1SessionLevelBotComment:

    def test_s1_1_bot_issue_comment_skipped(self):
        _clean()
        with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]), \
             patch("src.kernel.token_resolver.TokenResolver.resolve_config_level",
                   side_effect=lambda rk: _session_level_result()):
            result = _run(_issue_comment_payload("grape_bot"), "Note Hook")
        assert _skipped_rows("self_loop") == 1, "bot issue 评论必须被入口拦截并留痕"
        assert _skipped_rows() == 1, "不应产生其他 skip 记录"
        with db_lock:
            row = db.cursor().execute(
                "SELECT detail, event_type FROM event_skipped WHERE repo_key=? AND reason='self_loop'",
                (RK,)).fetchone()
        assert row[0] == "grape_bot" and row[1] == "issue_comment"

    def test_s1_2_bot_pr_comment_skipped(self):
        _clean()
        with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]), \
             patch("src.kernel.token_resolver.TokenResolver.resolve_config_level",
                   side_effect=lambda rk: _session_level_result()):
            _run(_pr_comment_payload("grape_bot"), "Note Hook")
        assert _skipped_rows("self_loop") == 1, "bot PR 评论（note_hook_pr）同样拦截"
        with db_lock:
            row = db.cursor().execute(
                "SELECT event_type FROM event_skipped WHERE repo_key=? AND reason='self_loop'",
                (RK,)).fetchone()
        assert row[0] == "note_hook_pr"

    def test_s1_3_user_comment_not_intercepted(self):
        _clean()
        with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]), \
             patch("src.kernel.token_resolver.TokenResolver.resolve_config_level",
                   side_effect=lambda rk: _session_level_result()):
            _run(_issue_comment_payload("alice"), "Note Hook")
        assert _skipped_rows("self_loop") == 0, "真实用户评论不得被入口拦截"

class TestS2RepoBotLevelRegression:

    def test_s2_1_repo_bot_level_bot_comment_still_skipped(self):
        _clean()
        from src.kernel.token_resolver import TokenResult
        _bot_level = TokenResult(token="REPO_BOT", level="repo_bot",
                                 provider=MagicMock(), repo_key=RK)
        with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]), \
             patch("src.kernel.token_resolver.TokenResolver.resolve_config_level",
                   side_effect=lambda rk: _bot_level):
            _run(_issue_comment_payload("grape_bot"), "Note Hook")
        assert _skipped_rows("self_loop") == 1, "repo_bot 级仓库 bot 评论仍被拦截"

    def test_s2_2_repo_bot_level_user_comment_not_skipped(self):
        _clean()
        with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]), \
             patch("src.kernel.token_resolver.TokenResolver.resolve_config_level",
                   side_effect=lambda rk: _session_level_result()):
            _run(_issue_comment_payload("bob"), "Note Hook")
        assert _skipped_rows("self_loop") == 0

class TestS3NonCommentEvents:

    def test_s3_1_bot_subtask_issue_opened_allowed(self):
        _clean()
        with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]), \
             patch("src.kernel.token_resolver.TokenResolver.resolve_config_level",
                   side_effect=lambda rk: _session_level_result()):
            _run(_issue_opened_payload("grape_bot", description="## 父任务\n#1"), "Issue Hook")
        assert _skipped_rows("self_loop") == 0, "子任务豁免被入口拦截破坏（回归！）"

    def test_s3_3_pr_family_not_touched_by_entry_intercept(self):
        _clean()
        payload = {
            "object_kind": "merge_request",
            "project": {"path_with_namespace": "test/i453"},
            "object_attributes": {"iid": 3, "action": "open", "title": "PR"},
            "user": {"username": "grape_bot"},
        }
        with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]), \
             patch("src.kernel.token_resolver.TokenResolver.resolve_config_level",
                   side_effect=lambda rk: _session_level_result()):
            _run(payload, "Merge Request Hook")
        assert _skipped_rows("self_loop") == 0, "PR 族不应被评论族入口拦截"

class TestS5GuardEdges:

    def test_s5_1_empty_actor_no_intercept_no_crash(self):
        _clean()
        payload = _issue_comment_payload("")
        with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]):
            _run(payload, "Note Hook")
        assert _skipped_rows("self_loop") == 0

    def test_s5_3_empty_bot_usernames_degrades_to_no_intercept(self):
        _clean()
        with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=[]), \
             patch("src.kernel.token_resolver.TokenResolver.resolve_config_level",
                   side_effect=lambda rk: _session_level_result()):
            _run(_issue_comment_payload("grape_bot"), "Note Hook")
        assert _skipped_rows("self_loop") == 0, "降级为不拦截（不误杀），由原 handler 链兜底"
