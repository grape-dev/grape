"""Issue #6869：行锁打断的补偿终态归因透传、锁类退避与自检分桶。

覆盖验收（Spec Phase 3）：
- 锁类（1205）失败在独立预算内重试后收敛，事件不落补偿文案；
- 锁类失败用尽预算 → 任务终态仍提交、failure_info.phase=cascade_converge、
  事件不被写成合成补偿终态；
- 事件已带 phase=cascade_converge 时，后续收敛带「未收敛原因」落库，
  is_sourceless_compensation() 不再把它计成无源；
- 发布校验输出 unattributed / lock_aborted / deploy_lag / build_unknown 分桶，
  构建信息缺失时不得出现「未部署」措辞；
- 锁类退避的 sleep 发生在 db_lock / event_lock 之外。
"""
import json
import time
from datetime import datetime, timezone

import pytest

from src.domains.runtime.engine import cascade, service
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:test6869/repo"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv("CASCADE_ATOMIC_RETRY_ATTEMPTS", "1")
    monkeypatch.setenv("CASCADE_ATOMIC_RETRY_BASE_SECONDS", "0.001")
    monkeypatch.setenv("CASCADE_LOCK_RETRY_SECONDS", "0.05")
    monkeypatch.setenv("CASCADE_LOCK_RETRY_BASE_SECONDS", "0.001")
    monkeypatch.setenv("CASCADE_LOCK_RETRY_MAX_SECONDS", "0.002")
    monkeypatch.delenv("GRAPE_EXPECTED_CODE_VERSION", raising=False)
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
        c.execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test6869/%'")
        c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:test6869/%'")
        db.commit()


def _insert_event(seq, status="running", result="", failure_info="", cascade_reason=None,
                  completed_at=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status, agent_type, issue_id, "
            "scene_id, created_at, result, cascade_reason, failure_info, completed_at) "
            "VALUES (?, ?, 'a2a_event', ?, 'coding', '#6869', 'scene-6869', ?, ?, ?, ?, ?)",
            (seq, REPO, status, datetime.now(timezone.utc).isoformat(), result,
             cascade_reason, failure_info, completed_at))
        db.commit()


def _insert_task(task_id, event_seq, status="running", exit_code=None,
                 result_text="", errors=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "issue_id, repo_key, agent_type, prompt, status, created_at, exit_code, "
            "errors, result_text) VALUES (?, 'sess-6869', 0, ?, '#6869', ?, 'coding', "
            "'p', ?, ?, ?, ?, ?)",
            (task_id, event_seq, REPO, status,
             datetime.now(timezone.utc).isoformat(), exit_code, errors, result_text))
        db.commit()


def _event(seq):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, result, cascade_reason, report_missing, failure_info "
            "FROM events WHERE seq=?", (seq,)).fetchone()


def _task(task_id):
    with db_lock:
        return db.cursor().execute(
            "SELECT status FROM agent_tasks WHERE id=?", (task_id,)).fetchone()


def _failure_info(raw):
    return json.loads(raw) if raw else {}


def _lock_failure(event_seq, status):
    """模拟 impl 在 stage=update 被 1205 打断时登记的锁类失败。"""
    service._cascade_note_failure(event_seq, status or "",
                                 "update:db_error:OperationalError", lock=True)


def test_is_db_lock_error_classifies_only_lock_waits():
    """1205/1213 才算锁类：缺列/错配属恒定失败，不得被拖进锁类预算。"""
    from pymysql.err import OperationalError

    assert cascade.is_db_lock_error(
        OperationalError(1205, "Lock wait timeout exceeded; try restarting transaction"))
    assert cascade.is_db_lock_error(
        OperationalError(1213, "Deadlock found when trying to get lock"))
    assert not cascade.is_db_lock_error(
        RuntimeError("1054 Unknown column 'cascade_reason' in 'field list'"))


def test_lock_wait_retries_under_budget_and_converges(monkeypatch):
    """计次重试设为 1：仅靠锁类预算重试，第 3 次成功收敛且无补偿文案。"""
    _insert_event(68690, status="running")
    _insert_task("task-6869-a", 68690, status="running")
    real = service._cascade_event_terminal
    calls = {"n": 0}

    def _flaky(cursor, event_seq, status, **kw):
        calls["n"] += 1
        if calls["n"] < 3:
            _lock_failure(event_seq, kw.get("task_status") or status)
            return False
        return real(cursor, event_seq, status, **kw)

    monkeypatch.setattr(service, "_cascade_event_terminal", _flaky)
    service.update_task_status("task-6869-a", "completed", exit_code=0,
                               result_text="Agent 结论：锁重试后成功")
    assert calls["n"] == 3, "锁类失败必须在独立预算内重试（计次明天赋为 1）"
    assert _task("task-6869-a")[0] == "completed"
    row = _event(68690)
    assert row[0] == "completed"
    assert row[1] == "Agent 结论：锁重试后成功"
    assert row[2] == cascade.REASON_BACKFILLED


def test_lock_budget_exhausted_commits_task_and_attributes_failure(monkeypatch):
    """锁类失败用尽预算：任务终态提交，事件仍活跃且带 cascade_converge 归因。"""
    _insert_event(68691, status="running")
    _insert_task("task-6869-b", 68691, status="running")
    calls = {"n": 0}

    def _always_lock(cursor, event_seq, status, **kw):
        calls["n"] += 1
        _lock_failure(event_seq, kw.get("task_status") or status)
        return False

    monkeypatch.setattr(service, "_cascade_event_terminal", _always_lock)
    service.update_task_status("task-6869-b", "completed", exit_code=0,
                               result_text="Agent 结论：终态已提交")
    assert calls["n"] == cascade.lock_retry_attempts()
    assert _task("task-6869-b")[0] == "completed"
    row = _event(68691)
    assert row[0] == "running", "事件写始终失败时保留活跃态，交给后续收敛"
    assert not (row[1] or "").strip(), "不得把合成补偿写成事件结论"
    info = _failure_info(row[4])
    assert info.get("phase") == cascade.FAILURE_PHASE_CASCADE_CONVERGE
    assert info.get("error_code") == cascade.ERROR_CODE_CASCADE_CONVERGE


def test_converge_passes_existing_phase_and_is_not_sourceless():
    """已带 cascade_converge 的事件再收敛：文案写明未收敛原因，且不计入无源。"""
    _insert_event(68692, status="running", failure_info=json.dumps({
        "phase": cascade.FAILURE_PHASE_CASCADE_CONVERGE,
        "error_code": cascade.ERROR_CODE_CASCADE_CONVERGE,
        "original_report_missing": True,
    }))
    _insert_task("task-6869-c", 68692, status="completed", exit_code=0)
    res = service.converge_event_to_task("task-6869-c")
    assert res["status"] == "converged"
    row = _event(68692)
    assert row[0] == "completed"
    assert row[1].startswith(cascade.CASCADE_CAUSE_NOTICE)
    assert f"{cascade.UNCONVERGED_REASON_MARKER}{cascade.FAILURE_PHASE_CASCADE_CONVERGE}" in row[1]
    info = _failure_info(row[4])
    assert info.get("error_code") == cascade.ERROR_CODE_CASCADE_CONVERGE
    assert info.get("original_report_missing") is False
    assert cascade.is_sourceless_compensation(
        result_text=row[1], cascade_reason=row[2],
        failure_info=info) is False


def test_sweeper_entry_keeps_attribution_and_is_not_sourceless():
    """第三条入口（sweeper）同口径：带既有归因收敛，不升级成无源补偿。"""
    _insert_event(68693, status="running", failure_info=json.dumps({
        "phase": cascade.FAILURE_PHASE_CASCADE_CONVERGE,
        "error_code": cascade.ERROR_CODE_CASCADE_CONVERGE,
    }))
    _insert_task("task-6869-d", 68693, status="completed", exit_code=0)
    with db_lock:
        c = db.cursor()
        out = service._cascade_event_terminal(
            c, 68693, "completed", exit_code=0,
            triggered_by=cascade.TRIGGER_SWEEPER,
            task_status="completed", task_id="task-6869-d")
        db.commit()
    assert out is True
    row = _event(68693)
    info = _failure_info(row[4])
    assert info.get("phase") == cascade.FAILURE_PHASE_CASCADE_CONVERGE
    assert cascade.is_sourceless_compensation(
        result_text=row[1], cascade_reason=row[2], failure_info=info) is False


def test_audit_reports_buckets_and_never_claims_undeployed_without_build_sha(monkeypatch, caplog):
    """四桶互斥；构建 sha 不可得时报 build_unknown 且文案不含「未部署」。"""
    import src.api.db_setup as _db_setup

    monkeypatch.setattr(_db_setup, "get_min_code_version", lambda: "")
    monkeypatch.setattr("src.api.code_version.current_code_version",
                        lambda: "fp-f20f9ce9a775")
    now = datetime.now(timezone.utc).isoformat()
    _insert_event(68694, status="failed", completed_at=now,
                  cascade_reason=cascade.REASON_SYNTHESIZED,
                  result=f"{cascade.CASCADE_NOTICE}｜补偿路径=sweeper",
                  failure_info=json.dumps({"original_report_missing": True}))
    _insert_event(68695, status="failed", completed_at=now,
                  cascade_reason=cascade.REASON_SYNTHESIZED,
                  failure_info=json.dumps({
                      "phase": cascade.FAILURE_PHASE_CASCADE_CONVERGE,
                      "error_code": cascade.ERROR_CODE_CASCADE_CONVERGE}),
                  result=f"{cascade.CASCADE_CAUSE_NOTICE}｜补偿路径=sweeper"
                         f"｜{cascade.UNCONVERGED_REASON_MARKER}"
                         f"{cascade.FAILURE_PHASE_CASCADE_CONVERGE}")
    _insert_event(68696, status="failed", completed_at=now,
                  cascade_reason=cascade.REASON_SYNTHESIZED,
                  result=f"{cascade.CASCADE_CAUSE_NOTICE}｜补偿路径=sweeper"
                         f"｜原始错误=ProcessExitError",
                  failure_info=json.dumps({"error_type": "ProcessExitError",
                                           "original_report_missing": False}))

    caplog.set_level("DEBUG")
    out = service.audit_sourceless_cascade_compensations(window_hours=24)
    # 互斥分桶：未被锁类打断的无源补偿只落在 build_unknown 桶，不再重复计 unattributed。
    assert out["buckets"]["unattributed"] == 0
    assert out["buckets"]["lock_aborted"] == 1
    assert out["buckets"]["deploy_lag"] == 0
    assert out["buckets"]["build_unknown"] == 1
    assert (out["buckets"]["unattributed"] + out["buckets"]["lock_aborted"]
            + out["buckets"]["deploy_lag"] + out["buckets"]["build_unknown"]
            == out["sourceless"] + out["buckets"]["lock_aborted"])
    assert 68694 in out["seqs"] and 68695 not in out["seqs"]
    text = caplog.text
    assert "未部署" not in text, "构建信息缺失时不得声称未部署"
    assert "build_unknown=1" in text and "unattributed=0" in text


def test_audit_deploy_lag_comes_from_cluster_expected_version(monkeypatch, caplog):
    """端到端：期望版本取部署侧写入的 meta.min_code_version，落后才报 deploy_lag。"""
    import src.api.db_setup as _db_setup

    now = datetime.now(timezone.utc).isoformat()
    _insert_event(68698, status="failed", completed_at=now,
                  cascade_reason=cascade.REASON_SYNTHESIZED,
                  result=f"{cascade.CASCADE_NOTICE}｜补偿路径=sweeper",
                  failure_info=json.dumps({"original_report_missing": True}))
    monkeypatch.setattr("src.api.code_version.current_code_version",
                        lambda: "g-2026.12.01-abc123def456")
    monkeypatch.setattr(_db_setup, "get_min_code_version", lambda: "2026.12.10")

    caplog.set_level("DEBUG")
    out = service.audit_sourceless_cascade_compensations(window_hours=24)
    assert out["build"]["state"] == "deploy_lag"
    assert out["build"]["expected"] == "2026.12.10"
    assert out["buckets"]["deploy_lag"] == 1
    assert out["buckets"]["unattributed"] == 0
    assert "未部署" in caplog.text


def test_audit_build_newer_than_expected_is_not_deploy_lag(monkeypatch, caplog):
    """构建比期望新（热修/预发）不是「修复未部署」：按版本先后定序而非相等比较。"""
    import src.api.db_setup as _db_setup

    now = datetime.now(timezone.utc).isoformat()
    _insert_event(68699, status="failed", completed_at=now,
                  cascade_reason=cascade.REASON_SYNTHESIZED,
                  result=f"{cascade.CASCADE_NOTICE}｜补偿路径=sweeper",
                  failure_info=json.dumps({"original_report_missing": True}))
    monkeypatch.setattr("src.api.code_version.current_code_version",
                        lambda: "g-2026.12.20-abc123def456")
    monkeypatch.setattr(_db_setup, "get_min_code_version", lambda: "2026.12.10")

    caplog.set_level("DEBUG")
    out = service.audit_sourceless_cascade_compensations(window_hours=24)
    assert out["build"]["state"] == "deployed"
    assert out["buckets"]["unattributed"] == 1
    assert out["buckets"]["deploy_lag"] == 0
    assert "未部署" not in caplog.text


def test_deploy_state_hint_only_claims_undeployed_for_deploy_lag():
    lag = {"state": "deploy_lag", "version": "g-2026.12.01-aaaa", "expected": "g-2026.12.10-bbbb"}
    unknown = {"state": "build_unknown", "version": "fp-f20f9ce9a775", "expected": ""}
    assert "未部署" in service._deploy_state_hint(lag)
    assert "未部署" not in service._deploy_state_hint(unknown)


def test_lock_retry_sleeps_outside_db_and_event_locks(monkeypatch):
    """退避必须发生在 db_lock / event_lock 之外（锁内 sleep 会放大争用）。"""
    _insert_event(68697, status="running")
    _insert_task("task-6869-e", 68697, status="running")

    depth = {"n": 0, "slept_inside": 0}

    class _ProbeLock:
        def __enter__(self):
            depth["n"] += 1
            return self

        def __exit__(self, *exc):
            depth["n"] -= 1
            return False

    import src.kernel.lock_instrument as lock_instrument

    monkeypatch.setattr(service, "db_lock", _ProbeLock())
    monkeypatch.setattr(lock_instrument, "event_lock", lambda seq: _ProbeLock())
    real_sleep = time.sleep

    def _sleep(seconds):
        if depth["n"]:
            depth["slept_inside"] += 1
        real_sleep(min(seconds, 0.001))

    monkeypatch.setattr(time, "sleep", _sleep)
    real = service._cascade_event_terminal
    calls = {"n": 0}

    def _flaky(cursor, event_seq, status, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            _lock_failure(event_seq, kw.get("task_status") or status)
            return False
        return real(cursor, event_seq, status, **kw)

    monkeypatch.setattr(service, "_cascade_event_terminal", _flaky)
    service.update_task_status("task-6869-e", "completed", exit_code=0,
                               result_text="Agent 结论：锁外退避后收敛")
    assert calls["n"] == 2
    assert depth["n"] == 0
    assert depth["slept_inside"] == 0
    assert _event(68697)[0] == "completed"


def test_converge_accepts_error_code_only_attribution():
    """只落 error_code=cascade_converge 的事件同样进自证分支（phase 可能被旧版本抹掉）。"""
    _insert_event(68702, status="running", failure_info=json.dumps({
        "error_code": cascade.ERROR_CODE_CASCADE_CONVERGE,
        "original_report_missing": True,
    }))
    _insert_task("task-6869-g", 68702, status="completed", exit_code=0)
    res = service.converge_event_to_task("task-6869-g")
    assert res["status"] == "converged"
    row = _event(68702)
    assert f"{cascade.UNCONVERGED_REASON_MARKER}{cascade.FAILURE_PHASE_CASCADE_CONVERGE}" in row[1]
    info = _failure_info(row[4])
    assert info.get("phase") == cascade.FAILURE_PHASE_CASCADE_CONVERGE
    assert info.get("original_report_missing") is False
    assert cascade.is_sourceless_compensation(
        result_text=row[1], cascade_reason=row[2], failure_info=info) is False


def test_phase_persist_attempts_once_inside_lock():
    """§6：锁内归因写只允许一次尝试，锁类异常直接返回 False，重试交给锁外。"""
    from pymysql.err import OperationalError

    class _LockCursor:
        def __init__(self):
            self.calls = 0

        def execute(self, *args, **kwargs):
            self.calls += 1
            raise OperationalError(1205, "Lock wait timeout exceeded")

    c = _LockCursor()
    assert service._persist_cascade_failure_phase(c, 68703, reason="in-lock") is False
    assert c.calls == 1, "锁内不得重试（每次 UPDATE 都可能等满锁等待超时）"


def test_phase_persist_deferred_retries_lock_class_outside_lock(monkeypatch):
    """锁外独立事务按墙钟预算重试锁类失败，最终落库归因。"""
    from pymysql.err import OperationalError

    _insert_event(68704, status="running")
    real = service._write_cascade_failure_phase
    calls = {"n": 0}

    def _flaky(cursor, event_seq, *, reason=""):
        calls["n"] += 1
        if calls["n"] < 3:
            raise OperationalError(1205, "Lock wait timeout exceeded")
        return real(cursor, event_seq, reason=reason)

    monkeypatch.setattr(service, "_write_cascade_failure_phase", _flaky)
    assert service._persist_cascade_failure_phase_deferred(68704, reason="post-lock") is True
    assert calls["n"] == 3
    info = _failure_info(_event(68704)[4])
    assert info.get("phase") == cascade.FAILURE_PHASE_CASCADE_CONVERGE
    assert info.get("error_code") == cascade.ERROR_CODE_CASCADE_CONVERGE


def test_attribution_persisted_after_db_lock_released(monkeypatch):
    """锁内归因写失败 → 提交并释放 db_lock 后由锁外独立事务补写（§6 单次持锁不增长）。"""
    _insert_event(68705, status="running")
    _insert_task("task-6869-h", 68705, status="running")
    depth = {"n": 0, "deferred_depth": None}

    class _ProbeLock:
        def __enter__(self):
            depth["n"] += 1
            return self

        def __exit__(self, *exc):
            depth["n"] -= 1
            return False

    monkeypatch.setattr(service, "db_lock", _ProbeLock())

    def _always_lock(cursor, event_seq, status, **kw):
        _lock_failure(event_seq, kw.get("task_status") or status)
        return False

    monkeypatch.setattr(service, "_cascade_event_terminal", _always_lock)
    monkeypatch.setattr(service, "_persist_cascade_failure_phase",
                        lambda cursor, seq, **kw: False)
    real_deferred = service._persist_cascade_failure_phase_deferred

    def _probe_deferred(seq, **kw):
        depth["deferred_depth"] = depth["n"]
        return real_deferred(seq, **kw)

    monkeypatch.setattr(service, "_persist_cascade_failure_phase_deferred",
                        _probe_deferred)
    service.update_task_status("task-6869-h", "completed", exit_code=0,
                               result_text="Agent 结论：终态已提交")
    assert depth["deferred_depth"] == 0, "补写必须在 db_lock 之外"
    info = _failure_info(_event(68705)[4])
    assert info.get("phase") == cascade.FAILURE_PHASE_CASCADE_CONVERGE
    assert info.get("error_code") == cascade.ERROR_CODE_CASCADE_CONVERGE