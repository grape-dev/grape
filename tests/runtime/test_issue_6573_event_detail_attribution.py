"""Issue #6573：events detail 的 task/runtime 归因与 timeout 独立终态。

- 归因只认与事件同仓库/同角色的任务：借号（指向他仓库任务）的历史行不再被展示成本
  事件的 task/runtime，避免跨引擎归因污染。
- timeout_failed 的独立终态结论以 completion_reason=timeout 暴露。
"""
import json

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.routes import events as events_route

REPO = "gitcode:test6573/detail"
OTHER_REPO = "gitcode:test6573/other"


@pytest.fixture(autouse=True)
def _clean():
    def _purge():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM events WHERE repo_key IN (?,?)", (REPO, OTHER_REPO))
            c.execute("DELETE FROM agent_tasks WHERE repo_key IN (?,?)", (REPO, OTHER_REPO))
            db.commit()

    _purge()
    yield
    _purge()


def _seed(seq=6573001):
    fi = json.dumps({"completion_reason": "timeout", "finish_reason": "timeout",
                     "error_type": "TimeoutError", "phase": "timeout"})
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, issue_id, event_type, agent_type, title, "
            "summary, status, started_at, completed_at, failure_info) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (seq, REPO, "#99", "a2a_event", "qa", "t", "s", "failed",
             "2026-12-10T07:32:32Z", "2026-12-10T09:04:52Z", fi))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, repo_key, "
            "agent_type, prompt, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("t_owner6573", "s", 1, seq, REPO, "qa", "p", "failed",
             "2026-12-10T07:32:32Z"))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, repo_key, "
            "agent_type, prompt, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("t_borrow6573", "s", 2, seq, OTHER_REPO, "qa", "p", "completed",
             "2026-12-10T08:00:00Z"))
        db.commit()
    return seq


def test_detail_ignores_borrowed_task_and_exposes_timeout(monkeypatch):
    seq = _seed()
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda user, repo: None)
    result = events_route.get_event_detail(seq, user={"id": "u"})

    assert result["task"]["task_id"] == "t_owner6573", "只认同仓库/同角色的归属任务"
    assert result["completion_reason"] == "timeout"
    assert result["failure_info"]["finish_reason"] == "timeout"