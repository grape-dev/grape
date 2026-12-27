import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock
from src.domains.mgmt import public as mgmt_public
from src.domains.runtime.engine import scheduler as S

RK = "gitcode:autopilot/test6694"
TID_BASE = 6694001
TID_MAIN = TID_BASE
TID_SKIP = TID_BASE + 1
TID_CANCEL = TID_BASE + 2
CLOCK_START = datetime(2026, 12, 12, 3, 5, 30, tzinfo=timezone(timedelta(hours=8)))

_PLAIN_FAIL_TEXT = "boom: agent internal error (Issue #6694 test)"


class FakeClock:

    def __init__(self, start=CLOCK_START):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now = self.now + timedelta(seconds=seconds)
        return self.now




def _clean():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM autopilot_executions WHERE task_id BETWEEN ? AND ?",
                      (TID_BASE, TID_BASE + 99))
        except Exception:
            pass
        try:
            c.execute("DELETE FROM autopilot_tasks WHERE id BETWEEN ? AND ?",
                      (TID_BASE, TID_BASE + 99))
        except Exception:
            pass
        db.commit()


def _mk_task(tid, cron="*/1 * * * *", max_retry=0):
    now_str = CLOCK_START.isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO autopilot_tasks (id, name, repo_key, agent_type, instruction, skill_name, "
            "cron, max_retry, enabled, last_run_at, next_run_at, created_at, updated_at, created_by, "
            "engine_runtime_ids, custom_fields, work_branch, engine_runtime_uids) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (int(tid), f"i6694-task-{tid}", RK, "issue", "巡检仓库并输出报告", "", cron,
             int(max_retry), 1, "", "", now_str, now_str, 0,
             "", "", "", ""))
        db.commit()


def _task_row(tid):
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT consecutive_failures, last_error_code, offline_since, backoff_until, "
            "circuit_paused, next_run_at FROM autopilot_tasks WHERE id=?", (int(tid),)).fetchone()


def _exec_count(tid):
    with db_lock:
        c = db.cursor()
        return int(c.execute("SELECT COUNT(*) FROM autopilot_executions WHERE task_id=?",
                             (int(tid),)).fetchone()[0] or 0)


def _fake_agent_failed_no_code(calls):

    def _fake(repo_key, task, exec_id):
        calls.append(exec_id)
        S._update_execution_result(exec_id, "failed", error=_PLAIN_FAIL_TEXT)

    return _fake


def _fake_agent_success(calls):
    def _fake(repo_key, task, exec_id):
        calls.append(exec_id)
        S._update_execution_result(exec_id, "success", result="ok")

    return _fake


def _fake_agent_skipped(calls):
    def _fake(repo_key, task, exec_id):
        calls.append(exec_id)
        S._update_execution_result(exec_id, "skipped", error="takeover guard hit (test)")

    return _fake


def _fake_agent_cancelled(calls):
    def _fake(repo_key, task, exec_id):
        calls.append(exec_id)
        S._update_execution_result(exec_id, "cancelled", error="killed by user (test)")

    return _fake


def _make_tick(tid, decisions):
    def _tick():
        tasks = {t["id"]: t for t in S._get_enabled_tasks()}
        task = tasks.get(tid)
        assert task is not None, f"task {tid} not enabled"
        row = mgmt_public.autopilot_task_last_run_any(tid)
        decision = S._scan_task_once(task, row[0] if row else "")
        decisions.append(decision)
        if decision == "dispatch":
            asyncio.run(S._execute_task(task))
        return decision

    return _tick




def test_normal_failure_three_ticks_backoff_and_circuit(monkeypatch, caplog):
    _clean()
    _mk_task(TID_MAIN)
    clock = FakeClock()
    monkeypatch.setattr(S, "_scheduler_now", clock)
    calls = []
    monkeypatch.setattr(S, "_execute_autopilot_agent", _fake_agent_failed_no_code(calls))
    alerts = []
    monkeypatch.setattr(S, "_notify_subscribers",
                        lambda task_id, exec_id, status, summary, findings:
                        alerts.append((task_id, exec_id, status, summary)))
    decisions = []
    tick = _make_tick(TID_MAIN, decisions)

    with caplog.at_level("ERROR"):
        assert tick() == "dispatch"
        consecutive, code, offline_since, backoff_until, paused, next_run = _task_row(TID_MAIN)
        assert consecutive == 1, _task_row(TID_MAIN)
        assert code == S.EXEC_FAILED_UNCLASSIFIED, _task_row(TID_MAIN)
        assert not offline_since, "普通失败无离线语义，offline_since 应为空"
        assert backoff_until, "普通失败必须进退避通道"
        assert int(paused) == 0
        assert "error_code=EXEC_FAILED_UNCLASSIFIED" in caplog.text, (
            "ERROR 日志必须带兜底错误码，不得空串归因")

        clock.advance(30)
        tasks = {t["id"]: t for t in S._get_enabled_tasks()}
        row = mgmt_public.autopilot_task_last_run_any(TID_MAIN)
        assert S._scan_task_once(tasks[TID_MAIN], row[0] if row else "") == "backoff"
        assert _exec_count(TID_MAIN) == 1, "退避窗口内不得新建 exec"

        clock.advance(30)
        assert tick() == "dispatch"
        assert _task_row(TID_MAIN)[0] == 2, _task_row(TID_MAIN)
        assert int(_task_row(TID_MAIN)[4]) == 0

        clock.advance(120)
        assert tick() == "dispatch"
        consecutive, code, offline_since, backoff_until, paused, next_run = _task_row(TID_MAIN)
        assert consecutive == 3, _task_row(TID_MAIN)
        assert code == S.EXEC_FAILED_UNCLASSIFIED, _task_row(TID_MAIN)
        assert int(paused) == 1, f"第 3 次连续失败应熔断: {_task_row(TID_MAIN)}"
        assert backoff_until, "熔断当轮也必须带退避截止"
        assert _exec_count(TID_MAIN) == 3

    assert len(alerts) == 1, f"熔断跃迁告警应恰好 1 次，实际 {len(alerts)} 次: {alerts}"
    task_id, exec_id, status, summary = alerts[0]
    assert task_id == TID_MAIN and status == "failed"
    assert S.EXEC_FAILED_UNCLASSIFIED in summary, f"告警须带可聚合错误码: {summary}"
    assert "熔断" in summary, summary
    assert "离线时长" in summary and "不适用" in summary, (
        f"普通失败无离线语义，告警不得伪装成引擎离线: {summary}")
    assert "请恢复绑定引擎" not in summary, f"普通失败不得误导为引擎恢复指引: {summary}"
    _clean()




def test_success_clears_failure_state(monkeypatch):
    _clean()
    _mk_task(TID_MAIN)
    clock = FakeClock()
    monkeypatch.setattr(S, "_scheduler_now", clock)
    calls = []
    monkeypatch.setattr(S, "_execute_autopilot_agent", _fake_agent_failed_no_code(calls))
    monkeypatch.setattr(S, "_notify_subscribers", lambda *a, **k: None)
    decisions = []
    tick = _make_tick(TID_MAIN, decisions)

    assert tick() == "dispatch"
    assert _task_row(TID_MAIN)[0] == 1
    assert _task_row(TID_MAIN)[1] == S.EXEC_FAILED_UNCLASSIFIED

    monkeypatch.setattr(S, "_execute_autopilot_agent", _fake_agent_success(calls))
    clock.advance(60)
    assert tick() == "dispatch", "退避到期应续跑"
    consecutive, code, offline_since, backoff_until, paused, next_run = _task_row(TID_MAIN)
    assert consecutive == 0 and code == "" and not backoff_until and int(paused) == 0, (
        f"成功后必须清空失败状态: {_task_row(TID_MAIN)}")
    _clean()


def test_skipped_clears_failure_state(monkeypatch):
    _clean()
    _mk_task(TID_SKIP)
    clock = FakeClock()
    monkeypatch.setattr(S, "_scheduler_now", clock)
    calls = []
    monkeypatch.setattr(S, "_execute_autopilot_agent", _fake_agent_failed_no_code(calls))
    monkeypatch.setattr(S, "_notify_subscribers", lambda *a, **k: None)
    decisions = []
    tick = _make_tick(TID_SKIP, decisions)

    assert tick() == "dispatch"
    assert _task_row(TID_SKIP)[0] == 1

    monkeypatch.setattr(S, "_execute_autopilot_agent", _fake_agent_skipped(calls))
    clock.advance(60)
    assert tick() == "dispatch", "退避到期应续跑（skipped 是非失败出口）"
    consecutive, code, offline_since, backoff_until, paused, next_run = _task_row(TID_SKIP)
    assert consecutive == 0 and code == "" and not backoff_until and int(paused) == 0, (
        f"skipped 后必须清空失败状态: {_task_row(TID_SKIP)}")
    _clean()


def test_cancelled_clears_failure_state(monkeypatch):
    _clean()
    _mk_task(TID_CANCEL)
    clock = FakeClock()
    monkeypatch.setattr(S, "_scheduler_now", clock)
    calls = []
    monkeypatch.setattr(S, "_execute_autopilot_agent", _fake_agent_failed_no_code(calls))
    monkeypatch.setattr(S, "_notify_subscribers", lambda *a, **k: None)
    decisions = []
    tick = _make_tick(TID_CANCEL, decisions)

    assert tick() == "dispatch"
    assert _task_row(TID_CANCEL)[0] == 1

    monkeypatch.setattr(S, "_execute_autopilot_agent", _fake_agent_cancelled(calls))
    clock.advance(60)
    assert tick() == "dispatch", "退避到期应续跑（cancelled 是非失败出口）"
    consecutive, code, offline_since, backoff_until, paused, next_run = _task_row(TID_CANCEL)
    assert consecutive == 0 and code == "" and not backoff_until and int(paused) == 0, (
        f"cancelled 后必须清空失败状态: {_task_row(TID_CANCEL)}")
    _clean()




def test_unclassified_placeholder_constant():
    assert S.EXEC_FAILED_UNCLASSIFIED not in S._ENV_FAILURE_CODES
    assert S._classify_env_error("", _PLAIN_FAIL_TEXT) == ""
