"""Issue #5380：工作区阶段异常归因口径收敛。

覆盖：
- baseline mismatch 文本在四个失败收口入口恒归 WorkspaceSetupError/workspace；
- 半截/仿写文本不误判为工作区阶段异常；
- 真实 SIGTERM 无阶段异常仍为 ProcessKilled/terminated，并保留 cause；
- 阶段异常 + 进程终止主归因取阶段异常，终止线索保留可查；
- 显式 cause 标签优先于阶段异常（#4448 语义）；
- failure_info → 根因类别 workspace / engine / dispatch。
"""
import json
import os
import sys
from datetime import datetime, timezone

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.domains.runtime.agents import failure_info as fi  # noqa: E402
from src.domains.runtime.engine import service  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

_E2E_REPO = "gitcode:issue5380/e2e"


def _e2e_wipe():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (_E2E_REPO,))
        c.execute("DELETE FROM events WHERE repo_key=?", (_E2E_REPO,))
        db.commit()


def _e2e_insert_event(seq):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status, issue_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (seq, _E2E_REPO, "a2a_event", "running", "#5380"),
        )
        db.commit()


def _e2e_insert_task(task_id, seq):
    ts = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "issue_id, repo_key, agent_type, prompt, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, "sess-5380-e2e", 7, seq, "#5380", _E2E_REPO, "coding",
             "p", "running", ts),
        )
        db.commit()


def _e2e_event_row(seq):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT result, failure_info FROM events WHERE seq=?", (seq,))
        row = c.fetchone()
    if not row:
        return "", {}
    return row[0] or "", json.loads(row[1]) if row[1] else {}

BASELINE_MSG = (
    "workspace baseline mismatch: issue=#5378 path=/tmp/wt "
    "expected_baseline=weekly-mys actual_head=abc ahead=1 behind=1 reason=diverged "
    "recovery_endpoint=/api/workspace/reset"
)


def test_four_entrypoints_all_collapse_baseline_mismatch():
    cases = [
        fi.finalize_failure_info(None, result=BASELINE_MSG, exit_code=-1),
        fi.fallback_failure_info(BASELINE_MSG, exit_code=-1),
        fi.failure_info_for_exit(None, BASELINE_MSG, -1),
        fi.failure_info_for_cascade(result=BASELINE_MSG, exit_code=-1),
    ]
    for info in cases:
        assert info["error_type"] == fi.WORKSPACE_SETUP_ERROR
        assert info["phase"] == fi.WORKSPACE_PHASE
        assert info["phase_label"] == "工作区准备阶段"
        assert info["upstream_error_type"] == "ProcessKilled"
        # exit_code=-1 是 fail_task 哨兵而非真实信号，不得伪造 SIGHUP/cause。
        assert not info.get("cause")
        assert "workspace baseline mismatch" in info["message"]


def test_workspace_stage_wins_over_timeout_failed_cascade():
    info = fi.failure_info_for_cascade(
        task_status="timeout_failed", result=BASELINE_MSG, exit_code=-1)
    assert info["error_type"] == fi.WORKSPACE_SETUP_ERROR
    assert info["phase"] == fi.WORKSPACE_PHASE


def test_partial_baseline_text_not_explicit_but_hint_buckets_workspace():
    # #5284 基线的粗粒度 workspace hint 已把任意 "workspace baseline mismatch"
    # 文本（即使被截断）归 workspace——这正是真实 200 字截断事件的需要；
    # #5380 的显式解析器仍要求 issue+reason 齐备，不被半截文本放宽。
    assert not fi.is_workspace_stage_error("workspace baseline mismatch: truncated")
    info = fi.failure_info_for_exit(None, "workspace baseline mismatch: truncated", -1)
    assert info["phase"] == fi.WORKSPACE_PHASE
    assert info["error_type"] == fi.WORKSPACE_SETUP_ERROR
    assert not info.get("upstream_error_type"), "非显式阶段异常不附终止线索"


def test_real_sigterm_without_stage_keeps_processkilled_with_cause():
    info = fi.failure_info_for_exit(["killed"], "进程被 SIGTERM 终止", -15)
    assert info["phase"] == "terminated"
    assert info["error_type"] == "ProcessKilled"
    assert "SIGTERM" in info["cause"]


def test_stage_exception_plus_termination_keeps_stage_primary():
    info = fi.finalize_failure_info(
        None, result=BASELINE_MSG, exit_code=-15)
    assert info["error_type"] == fi.WORKSPACE_SETUP_ERROR
    assert info["phase"] == fi.WORKSPACE_PHASE
    assert "SIGTERM" in info["cause"]
    assert info["upstream_error_type"] == "ProcessKilled"


def test_explicit_cause_label_wins_over_stage_text():
    info = fi.failure_info_for_exit(
        None, f"SIGTERM(cause=user_cancel) exit_code=-15 | {BASELINE_MSG}", -15)
    assert info["error_type"] == "CancelledByUser"
    assert info["phase"] == "cancelled"


def test_workspace_baseline_unavailable_error_code_detected():
    text = "无可校验基线：repo_base=/x error_code=WORKSPACE_BASELINE_UNAVAILABLE"
    info = fi.fallback_failure_info(text, exit_code=-1)
    assert info["error_type"] == fi.WORKSPACE_SETUP_ERROR
    assert info["phase"] == fi.WORKSPACE_PHASE


def test_from_exception_maps_workspace_stage():
    exc = RuntimeError(BASELINE_MSG)
    info = fi.failure_info_from_exception(exc, exit_code=-1)
    assert info["error_type"] == fi.WORKSPACE_SETUP_ERROR
    assert info["phase"] == fi.WORKSPACE_PHASE
    assert info["upstream_error_type"] == "RuntimeError"


def test_classify_root_cause_buckets():
    assert fi.classify_root_cause({"error_type": "WorkspaceSetupError",
                                   "phase": "workspace"}) == "workspace"
    assert fi.classify_root_cause({"error_type": "ProcessKilled",
                                   "phase": "terminated"}) == "engine"
    assert fi.classify_root_cause({"error_type": "DispatchError",
                                   "phase": "dispatch"}) == "dispatch"
    assert fi.classify_root_cause({}) == ""

REAL_TRUNCATED_MSG = (
    "workspace baseline mismatch: issue=#5380 "
    "path=/data/workspaces/grape-dev/grape/issues/5380/pr-2866/coding "
    "expected_baseline=weekly-mys "
    "actual_head=572187d1f97fc0c7ef59062d6f627643907b68a9 "
    "ahead=1 behind=1 reason=head_mismatch "
    "recovery_endpoint=/api/workspace/reset"
)[:200]
REAL_FULL_MSG = (
    "workspace baseline mismatch: issue=#5380 "
    "path=/data/workspaces/grape-dev/grape/issues/5380/pr-2866/coding "
    "expected_baseline=weekly-mys "
    "actual_head=572187d1f97fc0c7ef59062d6f627643907b68a9 "
    "ahead=1 behind=1 reason=head_mismatch "
    "recovery_endpoint=/api/workspace/reset"
)


def test_real_200_char_truncated_result_detected_from_full_errors():
    # 真实回放：result 展示文本被 [:200] 截断且不含 reason=；完整 error 在 errors。
    assert len(REAL_TRUNCATED_MSG) == 200
    assert "workspace baseline mismatch:" in REAL_TRUNCATED_MSG
    assert "reason=" not in REAL_TRUNCATED_MSG
    info = fi.failure_info_for_exit([REAL_FULL_MSG], REAL_TRUNCATED_MSG, -1)
    assert info["error_type"] == fi.WORKSPACE_SETUP_ERROR
    assert info["phase"] == fi.WORKSPACE_PHASE
    assert info["upstream_error_type"] == "ProcessKilled"
    assert not info.get("cause")


def test_structured_error_code_detected_even_with_truncated_message():
    evidence = {"error_code": "WORKSPACE_BASELINE_MISMATCH",
                "message": REAL_TRUNCATED_MSG}
    info = fi.failure_info_for_exit([evidence], REAL_TRUNCATED_MSG, -1)
    assert info["error_type"] == fi.WORKSPACE_SETUP_ERROR
    assert info["phase"] == fi.WORKSPACE_PHASE


def test_sentinel_exit_minus_one_does_not_fabricate_signal_cause():
    info = fi.failure_info_for_exit(None, "任务失败", -1)
    assert info["phase"] == "terminated"
    assert info["error_type"] == "ProcessKilled"
    assert not info.get("cause")
    assert "SIGHUP" not in info["message"]


def test_fail_task_end_to_end_attributes_workspace_from_full_error():
    # service.fail_task 端到端，且归因入口看完整 error，最终落库 failure_info 归 workspace。
    # Issue #6500：基线错误的展示用 result 不再截断到 200 字（behind=476 曾被读成 4），
    # ahead/behind/reason 全量透出；非基线失败仍按 200 字截断。
    seq = 538001
    task_id = "t_5380_e2e"
    _e2e_wipe()
    _e2e_insert_event(seq)
    _e2e_insert_task(task_id, seq)
    try:
        service.fail_task(task_id, REAL_FULL_MSG, exit_code=-1)

        result, info = _e2e_event_row(seq)
        assert len(REAL_FULL_MSG) > 200
        assert len(result) > 200, "基线错误 result 必须全量透出，不截断到 200 字"
        assert "reason=" in result, "Issue #6500：基线文案不得丢失 reason="
        assert "ahead=1" in result and "behind=1" in result
        assert info["error_type"] == fi.WORKSPACE_SETUP_ERROR
        assert info["phase"] == fi.WORKSPACE_PHASE
        assert fi.classify_root_cause(info) == "workspace"
        assert not info.get("cause"), "exit_code=-1 哨兵不伪造信号 cause"
    finally:
        _e2e_wipe()
