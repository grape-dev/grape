"""Issue #5380：工作区阶段异常归因口径收敛。

覆盖：
- baseline mismatch 文本在四个失败收口入口恒归 WorkspaceSetupError/workspace；
- 半截/仿写文本不误判为工作区阶段异常；
- 真实 SIGTERM 无阶段异常仍为 ProcessKilled/terminated，并保留 cause；
- 阶段异常 + 进程终止主归因取阶段异常，终止线索保留可查；
- 显式 cause 标签优先于阶段异常（#4448 语义）；
- failure_info → 根因类别 workspace / engine / dispatch。
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.domains.runtime.agents import failure_info as fi  # noqa: E402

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


def test_partial_baseline_text_is_not_workspace_stage():
    info = fi.failure_info_for_exit(None, "workspace baseline mismatch: truncated", -1)
    assert info["phase"] == "terminated"
    assert info["error_type"] == "ProcessKilled"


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
