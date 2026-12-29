"""Issue #7173：空 payload 错误帧必须携带可归因的结构化分类，且不被 exit_code=-1 覆盖。

覆盖：
- `_build_error_frame_result` 空 `str` / `dict` 输入产出 error_type/error_source/
  raw_type 等字段，并把同一份结构化帧交给上报链路（`_report_error_evidence`）。
- `failure_info_for_exit` 采信帧内结构化分类码（不是一律 ProcessKilled）；
  `empty_payload` 无真实终止证据时按可重试分类给出 redispatch。
- 引擎自带错误码（oom/killed/timeout）保留其语义，不覆盖成 EmptyPayload，也不
  把 killed/timeout 变成可自动重派。
- 真实信号终止（-9/-15）仍是进程死因的强证据，重试侧与 terminated 同侧。
- 显式 `retriable=False` 的帧不被丢弃，动作与标签同侧。
- `result_flags` / `completion_evidence` 空帧判定同源。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime.agents import failure_info as fi
from src.domains.runtime.engine import agent
from src.domains.runtime.engine import cloud_worker as cw
from src.domains.runtime.engine import completion_evidence as ce
from src.domains.runtime.engine import result_flags as rf


def test_empty_str_frame_carries_structured_classification():
    result = cw._build_error_frame_result("")
    assert result["_error_frame"] is True
    assert result["_error_frame_empty"] is True
    assert result["_error_code"] == "empty_payload"
    assert result["error_type"] == "EmptyPayload"
    assert result["error_source"] == "turn_error"
    assert result["raw_type"] == "str"
    frame = result["error_frames"][0]
    assert frame["error_code"] == "empty_payload"
    assert frame["raw_type"] == "str"
    assert frame["error_type"] == "EmptyPayload"
    assert frame["phase"] == "stream"
    assert frame["error_source"] == "turn_error"
    assert frame["error_kind"] == "empty_payload"
    assert frame["error_class"] == "upstream_transient"
    assert frame["retriable"] is True
    assert "empty payload" in frame["message"]


def test_empty_dict_frame_carries_structured_classification():
    result = cw._build_error_frame_result({})
    assert result["_error_frame_empty"] is True
    assert result["raw_type"] == "dict"
    frame = result["error_frames"][0]
    assert frame["raw_type"] == "dict"
    assert frame["error_type"] == "EmptyPayload"
    assert frame["error_code"] == "empty_payload"


def test_worker_reports_structured_frame_as_error_evidence():
    result = cw._build_error_frame_result("")
    frames = agent._report_error_evidence(result)
    assert frames == result["error_frames"]
    assert frames and frames[0]["error_type"] == "EmptyPayload"


def test_failure_info_takes_frame_classification_over_exit_code_sentinel():
    frame = cw._build_error_frame_result("")["error_frames"][0]
    info = fi.failure_info_for_exit(None, "", -1, error_frames=[frame])
    assert info["error_type"] == "EmptyPayload"
    assert info["phase"] == "stream"
    assert info["error_code"] == "empty_payload"
    assert info["error_class"] == "upstream_transient"
    assert info["retryable"] is True
    assert info["suggested_action"] == "redispatch"
    assert info["error_type"] != "ProcessKilled"


def test_real_termination_signal_still_wins_over_frame_classification():
    frame = cw._build_error_frame_result("")["error_frames"][0]
    info = fi.failure_info_for_exit(None, "", -9, error_frames=[frame])
    assert info["phase"] == "terminated"
    assert info["error_type"] == "ProcessKilled"
    assert info["retryable"] is False
    assert info["suggested_action"] == "manual_intervention"
    assert info["action_label"] == "需人工介入"


def test_sigterm_has_terminated_retry_side_not_frame_transient():
    frame = cw._build_error_frame_result("")["error_frames"][0]
    info = fi.failure_info_for_exit(None, "", -15, error_frames=[frame])
    assert info["phase"] == "terminated"
    assert info["error_type"] == "ProcessKilled"
    assert info["error_class"] == "task_failure"
    assert info["retryable"] is False
    assert info["suggested_action"] == "manual_intervention"
    assert info["action_label"] == "需人工介入"


def test_engine_oom_code_keeps_engine_classification_over_exit_sentinel():
    frame = cw._build_error_frame_result({"error_code": "oom"})["error_frames"][0]
    assert frame["error_kind"] == "oom"
    assert frame["error_type"] == "SandboxEvicted"
    assert frame["phase"] == "terminated"
    info = fi.failure_info_for_exit(None, "", -1, error_frames=[frame])
    assert info["error_type"] == "SandboxEvicted"
    assert info["phase"] == "terminated"
    assert info["error_code"] == "oom"
    assert info["error_type"] != "ProcessKilled"


def test_engine_killed_code_is_not_auto_redispatched():
    frame = cw._build_error_frame_result({"error_code": "killed"})["error_frames"][0]
    assert frame["error_type"] == "ProcessKilled"
    assert frame["phase"] == "terminated"
    info = fi.failure_info_for_exit(None, "", -1, error_frames=[frame])
    assert info["error_type"] == "ProcessKilled"
    assert info["retryable"] is False
    assert info["suggested_action"] == "manual_intervention"


def test_engine_timeout_code_is_not_auto_redispatched():
    frame = cw._build_error_frame_result({"error_code": "timeout"})["error_frames"][0]
    assert frame["error_type"] == "TimeoutError"
    assert frame["phase"] == "timeout"
    info = fi.failure_info_for_exit(None, "", -1, error_frames=[frame])
    assert info["error_type"] == "TimeoutError"
    assert info["phase"] == "timeout"
    assert info["retryable"] is False
    assert info["suggested_action"] == "manual_intervention"


def test_engine_error_kind_preserved_on_empty_payload():
    for kind, error_type, phase in (
        ("timeout", "TimeoutError", "timeout"),
        ("killed", "ProcessKilled", "terminated"),
    ):
        frame = cw._build_error_frame_result({"error_kind": kind})["error_frames"][0]
        assert frame["error_type"] == error_type, kind
        assert frame["phase"] == phase, kind
        assert frame["retriable"] is False, kind
        info = fi.failure_info_for_exit(None, "", -1, error_frames=[frame])
        assert info["error_type"] == error_type, kind
        assert info["retryable"] is False, kind
        assert info["suggested_action"] == "manual_intervention", kind


def test_sigkill_alias_is_process_killed_not_empty_payload():
    frame = cw._build_error_frame_result({"error_code": "sigkill"})["error_frames"][0]
    assert frame["error_code"] == "killed"
    assert frame["error_type"] == "ProcessKilled"
    assert frame["phase"] == "terminated"
    info = fi.failure_info_for_exit(None, "", -1, error_frames=[frame])
    assert info["error_type"] == "ProcessKilled"
    assert info["phase"] == "terminated"
    assert info["retryable"] is False
    assert info["suggested_action"] == "manual_intervention"


def test_oom_killed_alias_is_sandbox_evicted_not_empty_payload():
    frame = cw._build_error_frame_result({"error_code": "oom_killed"})["error_frames"][0]
    assert frame["error_code"] == "oom"
    assert frame["error_type"] == "SandboxEvicted"
    assert frame["phase"] == "terminated"
    info = fi.failure_info_for_exit(None, "", -1, error_frames=[frame])
    assert info["error_type"] == "SandboxEvicted"
    assert info["phase"] == "terminated"
    assert info["error_type"] != "EmptyPayload"


def test_timed_out_alias_is_timeout_not_empty_payload():
    frame = cw._build_error_frame_result({"error_code": "timed_out"})["error_frames"][0]
    assert frame["error_type"] == "TimeoutError"
    assert frame["phase"] == "timeout"
    assert frame["retriable"] is False


def test_failure_info_resolves_raw_alias_frame():
    info = fi.failure_info_for_exit(
        None, "", -1, error_frames=[{"error_code": "sigkill"}])
    assert info["error_type"] == "ProcessKilled"
    assert info["phase"] == "terminated"
    assert info["retryable"] is False


def test_explicit_non_retriable_frame_is_preserved():
    frame = {"error_type": "Boom", "phase": "execution", "retriable": False,
             "error_class": "upstream_transient",
             "suggested_action": "manual_intervention",
             "action_label": "可重新派发"}
    assert fi._structured_frame_fields([frame]) == ("", False)
    info = fi.failure_info_for_exit(None, "", -1, error_frames=[frame])
    assert info["retryable"] is False
    assert info["suggested_action"] == "manual_intervention"
    assert info["action_label"] == "需人工介入"


def test_retry_fields_keeps_action_consistent_with_explicit_retryable():
    retry = fi._retry_fields(message="opaque failure", retryable=True)
    assert retry["retryable"] is True
    assert retry["suggested_action"] == "redispatch"
    manual = fi._retry_fields(message="opaque failure", retryable=False)
    assert manual["retryable"] is False
    assert manual["suggested_action"] == "manual_intervention"


def test_empty_frame_evidence_shared_across_worker_and_completion():
    result = cw._build_error_frame_result("")
    assert result["_error_frame_empty"] is True
    assert result["_error_code"] == "empty_payload"
    frame = result["error_frames"][0]
    assert ce.has_real_error_frame([frame]) is True
    assert rf.result_failure_reason(result) == frame["message"]


def test_finalize_keeps_frame_classification_when_rebuilding():
    frame = cw._build_error_frame_result("")["error_frames"][0]
    info = fi.finalize_failure_info(None, exit_code=-1, error_frames=[frame])
    assert info["error_type"] == "EmptyPayload"
    assert info["phase"] == "stream"
    assert info["retryable"] is True
    assert info["suggested_action"] == "redispatch"


def test_worker_frame_keeps_upstream_explicit_non_retriable():
    frame = cw._build_error_frame_result(
        {"error_code": "empty_payload", "retriable": False})["error_frames"][0]
    assert frame["retriable"] is False
    assert frame["suggested_action"] == "manual_intervention"
    assert frame["action_label"] == "需人工介入"
