"""Issue #6669：终态收敛覆盖四类路径、补偿透传原始错误、sweeper 收紧与发布校验。

覆盖验收：
- 成功/失败/超时/取消四类终态均在同一事务收敛，事件 result 不写补偿文案；
- 无真实结论但有原始错误 → 补偿 result 透传原始错误与最后已知事件，不再只写「原始回报丢失」；
- 执行流已产出文本 → 回填最后一条 agent 文本，而不是合成补偿；
- sweeper 合成补偿前检查同事件无活跃主控（有活跃执行行时让位）；
- 发布校验命中无原始错误的补偿终态即告警。
"""
import json
from datetime import datetime, timezone

import pytest

from src.domains.runtime.engine import cascade, service
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:test6669/repo"
_ORIGINAL_ERROR = json.dumps([{
    "error_type": "ProcessExitError",
    "message": "ProcessExitError: worker process exited with code 1",
}], ensure_ascii=False)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv("CASCADE_ATOMIC_RETRY_ATTEMPTS", "2")
    monkeypatch.setenv("CASCADE_ATOMIC_RETRY_BASE_SECONDS", "0.001")
    service._reset_cascade_failure_backoff()
    service._SOURCELESS_ALERTED_SEQS.clear()
    _purge()
    yield
    service._reset_cascade_failure_backoff()
    service._SOURCELESS_ALERTED_SEQS.clear()
    _purge()


def _purge():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM task_messages WHERE task_id LIKE 'task-6669-%'")
        c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test6669/%'")
        c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:test6669/%'")
        db.commit()


def _insert_event(seq, status="running", cascade_reason=None, result="",
                  failure_info=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status, agent_type, issue_id, "
            "scene_id, created_at, result, cascade_reason, failure_info) "
            "VALUES (?, ?, 'a2a_event', ?, 'coding', '#6669', 'scene-6669', ?, ?, ?, ?)",
            (seq, REPO, status, datetime.now(timezone.utc).isoformat(),
             result, cascade_reason, failure_info))
        db.commit()


def _insert_task(task_id, event_seq, status="running", exit_code=None,
                 result_text="", errors=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "issue_id, repo_key, agent_type, prompt, status, created_at, exit_code, "
            "errors, result_text) VALUES (?, 'sess-6669', 0, ?, '#6669', ?, 'coding', "
            "'p', ?, ?, ?, ?, ?)",
            (task_id, event_seq, REPO, status,
             datetime.now(timezone.utc).isoformat(), exit_code, errors, result_text))
        db.commit()


def _insert_message(task_id, seq, content):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO task_messages (task_id, seq, type, content, actor, created_at) "
            "VALUES (?, ?, 'text', ?, 'agent', ?)",
            (task_id, seq, content, datetime.now(timezone.utc).isoformat()))
        db.commit()


def _event(seq):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, result, cascade_reason, failure_info FROM events WHERE seq=?",
            (seq,)).fetchone()


def _failure_info(raw):
    return json.loads(raw) if raw else {}


class TestFourTerminalPaths:
    @pytest.mark.parametrize("task_status,event_status,exit_code,seq", [
        ("completed", "completed", 0, 66700),
        ("failed", "failed", 1, 66701),
        ("timeout_failed", "failed", -1, 66702),
        ("cancelled", "cancelled", -1, 66703),
    ])
    def test_update_task_status_converges_each_terminal_class(
            self, task_status, event_status, exit_code, seq):
        _insert_event(seq, status="running")
        _insert_task(f"task-6669-{task_status}", seq, status="running")
        service.update_task_status(
            f"task-6669-{task_status}", task_status, exit_code=exit_code,
            result_text=f"真实结论：{task_status} 路径")
        row = _event(seq)
        assert row[0] == event_status
        assert row[1] == f"真实结论：{task_status} 路径"
        assert row[2] == cascade.REASON_BACKFILLED
        assert cascade.CASCADE_NOTICE not in (row[1] or "")


class TestCompensationPassthrough:
    def test_original_error_and_last_event_written_into_result(self):
        seq = 66691
        _insert_event(seq, status="running")
        _insert_task("task-6669-err", seq, status="failed", exit_code=1,
                     errors=_ORIGINAL_ERROR)

        with db_lock:
            c = db.cursor()
            assert service._cascade_event_terminal(
                c, seq, "failed", exit_code=1,
                triggered_by=cascade.TRIGGER_SWEEPER,
                task_status="failed", task_id="task-6669-err")
            db.commit()

        row = _event(seq)
        assert row[0] == "failed"
        assert "ProcessExitError" in (row[1] or "")
        assert "最后已知事件状态=running" in (row[1] or "")
        assert cascade.CASCADE_NOTICE not in (row[1] or "")
        assert not _failure_info(row[3]).get("original_report_missing")

    def test_last_agent_message_backfilled_instead_of_compensation(self):
        seq = 66692
        _insert_event(seq, status="running")
        _insert_task("task-6669-msg", seq, status="completed", exit_code=0,
                     result_text="")
        _insert_message("task-6669-msg", 1, "已完成交付，PR #123 已创建")

        res = service.converge_event_to_task("task-6669-msg")

        assert res["status"] == "converged"
        row = _event(seq)
        assert row[0] == "completed"
        assert row[1] == "已完成交付，PR #123 已创建"
        assert row[2] == cascade.REASON_BACKFILLED


class TestSweeperTightening:
    def test_active_sibling_blocks_synthesis(self):
        seq = 66693
        _insert_event(seq, status="running")
        _insert_task("task-6669-dead", seq, status="failed", exit_code=1,
                     errors=_ORIGINAL_ERROR)
        _insert_task("task-6669-live", seq, status="running")

        with db_lock:
            c = db.cursor()
            out = service._cascade_event_terminal(
                c, seq, "failed", exit_code=1,
                triggered_by=cascade.TRIGGER_SWEEPER,
                task_status="failed", task_id="task-6669-dead")
            db.commit()

        assert out is service.CASCADE_SKIPPED
        assert _event(seq)[0] == "running"


class TestReleaseAudit:
    def test_sourceless_compensation_is_flagged_and_sourced_is_not(self):
        now = datetime.now(timezone.utc).isoformat()
        _insert_event(66694, status="failed",
                      cascade_reason=cascade.REASON_SYNTHESIZED,
                      result=f"{cascade.CASCADE_NOTICE}｜补偿路径=sweeper",
                      failure_info=json.dumps({"original_report_missing": True}))
        with db_lock:
            db.cursor().execute("UPDATE events SET completed_at=? WHERE seq=?",
                                (now, 66694))
            db.commit()
        _insert_event(66695, status="failed",
                      cascade_reason=cascade.REASON_SYNTHESIZED,
                      result=(f"{cascade.CASCADE_CAUSE_NOTICE}｜补偿路径=sweeper"
                              f"｜原始错误=ProcessExitError"),
                      failure_info=json.dumps({"error_type": "ProcessExitError",
                                               "original_report_missing": False}))
        with db_lock:
            db.cursor().execute("UPDATE events SET completed_at=? WHERE seq=?",
                                (now, 66695))
            db.commit()

        out = service.audit_sourceless_cascade_compensations(window_hours=24)
        assert 66694 in out["seqs"]
        assert 66695 not in out["seqs"]
        assert 66694 in out["new_seqs"]
        assert out["sourceless"] >= 1

    def test_completed_sourceless_compensation_is_flagged(self):
        now = datetime.now(timezone.utc).isoformat()
        _insert_event(66696, status="completed",
                      cascade_reason=cascade.REASON_SYNTHESIZED,
                      result=f"{cascade.CASCADE_NOTICE}｜补偿路径=sweeper",
                      failure_info=json.dumps({"original_report_missing": True}))
        with db_lock:
            db.cursor().execute("UPDATE events SET completed_at=? WHERE seq=?",
                                (now, 66696))
            db.commit()

        out = service.audit_sourceless_cascade_compensations(window_hours=24)
        assert 66696 in out["seqs"]

    def test_repeated_audit_does_not_realert_same_seq(self):
        now = datetime.now(timezone.utc).isoformat()
        _insert_event(66697, status="failed",
                      cascade_reason=cascade.REASON_SYNTHESIZED,
                      result=f"{cascade.CASCADE_NOTICE}｜补偿路径=sweeper",
                      failure_info=json.dumps({"original_report_missing": True}))
        with db_lock:
            db.cursor().execute("UPDATE events SET completed_at=? WHERE seq=?",
                                (now, 66697))
            db.commit()

        first = service.audit_sourceless_cascade_compensations(window_hours=24)
        assert 66697 in first["new_seqs"]
        second = service.audit_sourceless_cascade_compensations(window_hours=24)
        assert 66697 not in second["new_seqs"]
