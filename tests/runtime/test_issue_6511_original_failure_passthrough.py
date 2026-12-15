"""Issue #6511：失败/补偿两条路径不丢原始错误与最后已知事件。

覆盖验收：
- 任务异常失败（如 ProcessExitError）→ events.failure_info 保留异常类型/摘要/exit_code
  与最后已知事件（状态、seq）、原始 task/event 关联；
- sweeper 系统补偿 → 优先透传原任务失败证据，不再用「系统补偿，原始回报丢失」覆盖根因；
- 原始证据缺失 → 显式标注 original_report_missing 并保留原始 task/event 关联。
"""
import json
from datetime import datetime, timezone

import pytest

from src.domains.runtime.agents.failure_info import parse_failure_info
from src.domains.runtime.engine import cascade, service
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:test6511/repo"


@pytest.fixture(autouse=True)
def _clean():
    _purge()
    yield
    _purge()


def _purge():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test6511/%'")
        c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:test6511/%'")
        db.commit()


def _insert_event(seq, status="running"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status, agent_type, issue_id, "
            "created_at) VALUES (?, ?, 'a2a_event', ?, 'coding', '#6511', ?)",
            (seq, REPO, status, datetime.now(timezone.utc).isoformat()),
        )
        db.commit()


def _insert_task(task_id, event_seq, status="failed", exit_code=1, errors="", result_text=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, issue_id, "
            "repo_key, agent_type, prompt, status, created_at, exit_code, errors, result_text) "
            "VALUES (?, 'sess-6511', 0, ?, '#6511', ?, 'coding', 'p', ?, ?, ?, ?, ?)",
            (task_id, event_seq, REPO, status,
             datetime.now(timezone.utc).isoformat(), exit_code, errors, result_text),
        )
        db.commit()


def _failure_info(seq):
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT failure_info FROM events WHERE seq=?", (seq,)).fetchone()
    return parse_failure_info(row[0] if row else None)


def _event_row(seq):
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT status, cascade_prev_event_status FROM events WHERE seq=?",
            (seq,)).fetchone()


_ORIGINAL_ERROR = json.dumps([{
    "error_type": "ProcessExitError",
    "message": "ProcessExitError: worker process exited with code 1\n"
               "Traceback (most recent call last):\n  File \"runner.py\", line 42",
}])


class TestFailurePath:
    def test_fail_task_persists_original_error_and_last_known_event(self):
        _insert_event(65111, status="running")
        _insert_task("task-6511-a", 65111, status="running")

        service.fail_task("task-6511-a", "ProcessExitError: worker exited with code 1",
                          exit_code=1)

        fi = _failure_info(65111)
        assert fi.get("error_type") == "ProcessExitError", fi
        assert "ProcessExitError" in (fi.get("message") or "")
        assert fi.get("exit_code") == 1
        assert fi.get("last_known_event", {}).get("status") == "running"
        assert fi.get("last_known_event", {}).get("seq") == 65111
        assert fi.get("original_task_id") == "task-6511-a"
        assert fi.get("original_event_seq") == 65111


class TestCompensationPath:
    def test_sweeper_cascade_preserves_original_error(self):
        _insert_event(65121, status="running")
        _insert_task("task-6511-b", 65121, status="failed", exit_code=1,
                     errors=_ORIGINAL_ERROR)

        with db_lock:
            c = db.cursor()
            assert service._cascade_event_terminal(
                c, 65121, "failed", exit_code=1,
                triggered_by=cascade.TRIGGER_SWEEPER,
                task_status="failed", task_id="task-6511-b")
            db.commit()

        fi = _failure_info(65121)
        assert fi.get("error_type") == "ProcessExitError", fi
        assert "worker process exited" in (fi.get("message") or "")
        assert fi.get("exit_code") == 1
        assert not fi.get("original_report_missing")
        assert fi.get("last_known_event", {}).get("status") == "running"
        assert fi.get("last_known_event", {}).get("seq") == 65121
        assert fi.get("original_task_id") == "task-6511-b"
        assert fi.get("original_event_seq") == 65121
        assert _event_row(65121)[1] == "running", "最后已知事件状态须保留"

    def test_missing_original_evidence_marks_report_missing(self):
        _insert_event(65122, status="running")
        _insert_task("task-6511-c", 65122, status="failed", exit_code=-1,
                     errors="", result_text="")

        with db_lock:
            c = db.cursor()
            assert service._cascade_event_terminal(
                c, 65122, "failed", exit_code=-1,
                triggered_by=cascade.TRIGGER_SWEEPER,
                task_status="failed", task_id="task-6511-c")
            db.commit()

        fi = _failure_info(65122)
        assert fi.get("original_report_missing") is True
        assert "原始回报丢失" in (fi.get("message") or "")
        assert fi.get("original_task_id") == "task-6511-c"
        assert fi.get("original_event_seq") == 65122
        assert fi.get("last_known_event", {}).get("status") == "running"

    def test_converge_event_carries_original_error(self):
        _insert_event(65123, status="running")
        _insert_task("task-6511-d", 65123, status="failed", exit_code=2,
                     errors=_ORIGINAL_ERROR)

        res = service.converge_event_to_task("task-6511-d")
        assert res["status"] == "converged"
        fi = _failure_info(65123)
        assert fi.get("error_type") == "ProcessExitError", fi
        assert fi.get("original_task_id") == "task-6511-d"


class TestParseRoundTrip:
    def test_parse_preserves_compensation_context(self):
        raw = json.dumps({
            "error_type": "ProcessExitError",
            "phase": "execution",
            "message": "boom",
            "last_known_event": {"status": "running", "seq": 1},
            "original_task_id": "t-1",
            "original_event_seq": 1,
            "original_report_missing": True,
            "stack_summary": "Traceback ...",
        })
        parsed = parse_failure_info(raw)
        assert parsed["last_known_event"] == {"status": "running", "seq": 1}
        assert parsed["original_task_id"] == "t-1"
        assert parsed["original_event_seq"] == 1
        assert parsed["original_report_missing"] is True
        assert parsed["stack_summary"] == "Traceback ..."