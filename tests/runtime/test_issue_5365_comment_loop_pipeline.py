# -*- coding: utf-8 -*-
"""Issue #5365：issue_comment 派发入口过滤链路（run_pipeline 级回归）。

覆盖：
- 非 bot 账号但正文以 ``[<Role> Agent]`` 开头的回执评论在 L1 被 skip，
  并落 ``event_skipped``（reason=``agent_self_comment_prefix``）；
- 原生 note hook 不携带 parent/loop 字段，不触发 loop 终止（来源契约）；
- 携带线程祖先的调用方显式提供 ``loop_depth`` 达阈值时，评论链在派发前终止，
  落 ``event_skipped``（reason=``comment_loop_exceeded``）。
"""
import json
import sqlite3
import sys
import threading

import pytest

_PATCH_DB_MODULES = (
    "src.kernel.session_manager", "src.domains.runtime.event_store", "src.domains.runtime.pipeline.event_pipeline",
    "src.domains.mgmt.user.db", "src.api.session_store", "src.domains.runtime.issues_center",
    "src.api.db_setup", "src.domains.runtime.routes.events", "src.api.token_resolver",
)

RK = "gitcode:test/i5365"
NUM = 5365


@pytest.fixture(autouse=True)
def _mock_db(monkeypatch):
    import src.kernel.session_manager as _sm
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
    yield
    try:
        from src.domains.runtime.pipeline.event_pipeline import wait_pi_refresh_drain
        wait_pi_refresh_drain(timeout=35.0)
    except Exception:
        pass
    _conn.close()


from src.domains.runtime.pipeline import event_pipeline as ep  # noqa: E402


class _DbProxy:
    """动态转发到当前 session_manager.db（被 fixture patch 后即 mock 库）。"""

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


def _clean():
    with db_lock:
        c = db.cursor()
        for sql in (
            "DELETE FROM events WHERE repo_key LIKE 'gitcode:test/i5365%'",
            "DELETE FROM event_skipped WHERE repo_key LIKE 'gitcode:test/i5365%'",
            "DELETE FROM event_active_guard WHERE repo_key LIKE 'gitcode:test/i5365%'",
            "DELETE FROM issue WHERE repo_key LIKE 'gitcode:test/i5365%'",
            "DELETE FROM issue_state WHERE repo_key LIKE 'gitcode:test/i5365%'",
            "DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test/i5365%'",
        ):
            try:
                c.execute(sql)
            except Exception:
                pass
        db.commit()


def _seed_issue(status="processing", num=NUM):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status) VALUES (?,?,?,?,?,?,?)",
            (2, "realuser", RK, num, "标题", "desc", status))
        c.execute(
            "INSERT INTO issue_state (repo_key, issue_id, stage, owner_agent) "
            "VALUES (?,?,?,?)", (RK, f"#{num}", "coding", "coding"))
        db.commit()


def _skills():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("SELECT reason FROM event_skipped WHERE repo_key=? "
                      "ORDER BY rowid DESC LIMIT 10", (RK,))
            return [r[0] for r in c.fetchall()]
        except Exception:
            return []


def _run(note, *, username="agentuser", cid=90001, extra_oa=None):
    payload = {
        "object_kind": "note",
        "project": {"path_with_namespace": "test/i5365"},
        "object_attributes": {
            "noteable_type": "Issue", "noteable_iid": NUM,
            "note": note, "id": cid,
        },
        "user": {"username": username},
    }
    if extra_oa:
        payload["object_attributes"].update(extra_oa)
    raw = json.dumps(payload).encode()
    return ep.run_pipeline(raw, {"X-GitCode-Event": "Note Hook"},
                           account="test/i5365", repo_key_override="test/i5365")


def test_agent_prefixed_comment_skipped():
    _clean()
    _seed_issue()
    _run("[Coding Agent] 已完成实现，请审查。")
    # L1 准入过滤走既有通道留痕（event_skipped），不建派发事件。
    assert any(r.startswith("agent_self_comment_prefix") for r in _skills()), _skills()


def test_native_note_hook_without_loop_fields_not_terminated():
    _clean()
    _seed_issue()
    result = _run("请确认这个行为是否正常", username="realuser", cid=90003)
    assert result.get("skipped") != "comment_loop_exceeded", result
    assert "comment_loop_exceeded" not in _skills(), _skills()


def test_loop_depth_exceeded_terminates():
    _clean()
    _seed_issue()
    result = _run("继续处理这条回执", username="realuser", cid=90002,
                  extra_oa={"loop_depth": 3, "parent_comment_id": "1"})
    assert result.get("skipped") == "comment_loop_exceeded", result
    assert "comment_loop_exceeded" in _skills(), _skills()