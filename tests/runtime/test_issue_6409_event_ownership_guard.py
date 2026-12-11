"""Issue #6409：事件结果归档 issue/task 绑定校验与告警。

Seam（写入路径）：
- ``update_event_complete`` / ``update_event_status``：调用方声明期望 (repo_key,
  issue_id) 时，事件行归属不符 → rowcount=0 且拒绝写入（状态/结果不变），并落
  WARN 告警；归属一致或未声明期望时保持既有行为。
- ``_set_task_late_result``：task.event_seq 指向的事件行归属与 task 的
  (repo_key, issue_id) 不一致 → 拒绝补挂（事件与任务行都不改）。
"""
import logging
import os
import sqlite3
import tempfile

import pytest

_EVENT_DDL = """
CREATE TABLE events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_key TEXT, issue_id TEXT, event_type TEXT, source TEXT, agent_type TEXT,
    title TEXT, actor TEXT, summary TEXT, payload TEXT, status TEXT, result TEXT,
    runtime TEXT, skill TEXT, exit_code INTEGER, duration REAL, agent_logs TEXT,
    structured_output TEXT, failure_info TEXT, failed_node TEXT,
    started_at TEXT, completed_at TEXT, created_at TEXT
)
"""


def _insert_event(conn, seq, status="running", repo="test/repo", issue="#1",
                  result=""):
    conn.execute(
        "INSERT INTO events (seq, repo_key, issue_id, event_type, agent_type, "
        "status, result, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (seq, repo, issue, "a2a_event", "coding", status, result,
         "2026-11-01 10:00:00"))
    conn.commit()


def _row(conn, seq):
    return conn.execute(
        "SELECT status, result FROM events WHERE seq=?", (seq,)).fetchone()


@pytest.fixture
def es_db(monkeypatch):
    _tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    _tmp.close()
    conn = sqlite3.connect(_tmp.name, check_same_thread=False)
    conn.executescript(_EVENT_DDL)
    conn.commit()
    monkeypatch.setattr("src.domains.runtime.event_store.db", conn)
    # 列探测缓存全局共享，换库后必须重探，否则读到上一个库的列集合。
    monkeypatch.setattr("src.domains.runtime.event_store._EVENTS_COLUMNS_CACHE", None)
    yield conn
    conn.close()
    os.unlink(_tmp.name)


class TestUpdateEventCompleteOwnership:
    def test_matching_owner_writes(self, es_db):
        from src.domains.runtime.event_store import update_event_complete
        _insert_event(es_db, 6401, issue="#6409")
        update_event_complete(6401, "completed", exit_code=0, result="ok",
                              repo_key="test/repo", issue_id="6409")
        assert _row(es_db, 6401) == ("completed", "ok")

    def test_mismatched_issue_rejected_and_warned(self, es_db, caplog):
        from src.domains.runtime.event_store import update_event_complete
        _insert_event(es_db, 6402, issue="#6409")
        caplog.set_level(logging.WARNING)
        update_event_complete(6402, "completed", exit_code=0, result="leak",
                              repo_key="test/repo", issue_id="9999")
        assert _row(es_db, 6402) == ("running", ""), \
            "归属不符的事件不得被写入状态/结果"
        assert any("ownership mismatch" in r.message for r in caplog.records), \
            "归属不符必须产生可观测告警"

    def test_mismatched_repo_rejected(self, es_db):
        from src.domains.runtime.event_store import update_event_complete
        _insert_event(es_db, 6403, repo="test/repo", issue="#6409")
        update_event_complete(6403, "failed", exit_code=1, result="leak",
                              repo_key="other/repo", issue_id="6409")
        assert _row(es_db, 6403) == ("running", "")

    def test_unscoped_call_keeps_legacy_behavior(self, es_db):
        from src.domains.runtime.event_store import update_event_complete
        _insert_event(es_db, 6404, issue="#6409")
        update_event_complete(6404, "completed", exit_code=0, result="ok")
        assert _row(es_db, 6404) == ("completed", "ok")

    def test_pr_pseudo_id_distinguishes_same_repo(self, es_db):
        from src.domains.runtime.event_store import update_event_complete
        _insert_event(es_db, 6405, issue="#pr_123")
        update_event_complete(6405, "completed", exit_code=0, result="leak",
                              repo_key="test/repo", issue_id="#pr_456")
        assert _row(es_db, 6405) == ("running", ""), \
            "同仓不同 PR 的伪 issue_id 不得被判为同一归属"

    def test_missing_event_is_noop_without_crash(self, es_db):
        from src.domains.runtime.event_store import update_event_complete
        update_event_complete(6499, "completed", exit_code=0, result="x",
                              repo_key="test/repo", issue_id="6409")
        assert _row(es_db, 6499) is None, \
            "事件不存在时保持既有 no-op 语义，不抛异常、不误写"


class TestUpdateEventStatusOwnership:
    def test_matching_owner_writes(self, es_db):
        from src.domains.runtime.event_store import update_event_status
        _insert_event(es_db, 6411, issue="#6409")
        update_event_status(6411, "completed", repo_key="test/repo",
                            issue_id="6409")
        assert _row(es_db, 6411)[0] == "completed"

    def test_mismatched_issue_rejected_and_warned(self, es_db, caplog):
        from src.domains.runtime.event_store import update_event_status
        _insert_event(es_db, 6412, issue="#6409")
        caplog.set_level(logging.WARNING)
        update_event_status(6412, "failed", result="leak",
                            repo_key="test/repo", issue_id="9999")
        assert _row(es_db, 6412) == ("running", ""), \
            "归属不符的 failed 终态不得落库"
        assert any("ownership mismatch" in r.message for r in caplog.records)


def _svc_conn(seq, repo, issue, status="failed", result=""):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute(
        "CREATE TABLE events (seq INTEGER PRIMARY KEY, repo_key TEXT, issue_id TEXT, "
        "event_type TEXT, agent_type TEXT, status TEXT, result TEXT, "
        "completed_at TEXT, structured_output TEXT)")
    conn.execute(
        "CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, status TEXT, "
        "event_seq INTEGER DEFAULT 0, result_text TEXT, exit_code INTEGER, "
        "completed_at TEXT)")
    conn.execute(
        "INSERT INTO events (seq, repo_key, issue_id, event_type, agent_type, "
        "status, result) VALUES (?,?,?,?,?,?,?)",
        (seq, repo, issue, "a2a_event", "coding", status, result))
    conn.execute(
        "INSERT INTO agent_tasks (id, status, event_seq, result_text) "
        "VALUES ('t6409', 'failed', ?, '')", (seq,))
    conn.commit()
    return conn


class TestSetTaskLateResultOwnership:
    def test_mismatched_owner_rejected(self, monkeypatch):
        from src.domains.runtime.engine import service as svc
        conn = _svc_conn(6421, "test/repo", "#6409")
        monkeypatch.setattr(svc, "_rt_db", conn)
        task = {"id": "t6409", "event_seq": 6421,
                "repo_key": "test/repo", "issue_id": "9999"}
        try:
            svc._set_task_late_result(
                "t6409", task, '{"actions":["a"],"conclusion":"c"}', "completed")
            row = conn.execute(
                "SELECT status, result FROM events WHERE seq=6421").fetchone()
            assert row == ("failed", ""), "归属不符的 late-report 不得改写事件"
            trow = conn.execute(
                "SELECT status, result_text FROM agent_tasks WHERE id='t6409'"
            ).fetchone()
            assert trow == ("failed", ""), "归属不符时任务行同样不补挂"
        finally:
            conn.close()

    def test_pr_pseudo_id_distinguishes_same_repo(self, monkeypatch):
        from src.domains.runtime.engine import service as svc
        conn = _svc_conn(6423, "test/repo", "#pr_123")
        monkeypatch.setattr(svc, "_rt_db", conn)
        task = {"id": "t6409", "event_seq": 6423,
                "repo_key": "test/repo", "issue_id": "#pr_456"}
        try:
            svc._set_task_late_result(
                "t6409", task, '{"actions":["a"],"conclusion":"c"}', "completed")
            row = conn.execute(
                "SELECT status, result FROM events WHERE seq=6423").fetchone()
            assert row == ("failed", ""), "同仓不同 PR 的 late-report 不得改写事件"
        finally:
            conn.close()

    def test_pr_pseudo_id_matching_attaches(self, monkeypatch):
        from src.domains.runtime.engine import service as svc
        conn = _svc_conn(6424, "test/repo", "#pr_123")
        monkeypatch.setattr(svc, "_rt_db", conn)
        task = {"id": "t6409", "event_seq": 6424,
                "repo_key": "test/repo", "issue_id": "#pr_123"}
        try:
            payload = '{"actions":["a"],"conclusion":"c"}'
            svc._set_task_late_result("t6409", task, payload, "completed")
            row = conn.execute(
                "SELECT status, result FROM events WHERE seq=6424").fetchone()
            assert row == ("completed", payload)
        finally:
            conn.close()

    def test_matching_owner_attaches(self, monkeypatch):
        from src.domains.runtime.engine import service as svc
        conn = _svc_conn(6422, "test/repo", "#6409")
        monkeypatch.setattr(svc, "_rt_db", conn)
        task = {"id": "t6409", "event_seq": 6422,
                "repo_key": "test/repo", "issue_id": "6409"}
        try:
            payload = '{"actions":["a"],"conclusion":"c"}'
            svc._set_task_late_result("t6409", task, payload, "completed")
            row = conn.execute(
                "SELECT status, result FROM events WHERE seq=6422").fetchone()
            assert row == ("completed", payload)
            trow = conn.execute(
                "SELECT status FROM agent_tasks WHERE id='t6409'").fetchone()
            assert trow[0] == "completed"
        finally:
            conn.close()