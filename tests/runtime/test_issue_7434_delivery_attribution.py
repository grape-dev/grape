"""Issue #7434：交付核实失败的归因落 completion_gate，不按 result_text 关键词猜阶段。

覆盖：
① 统一入口产出的错误项自带 phase/error_type；
② 显式归因条目优先于「超时」关键词，message 取核实 reason；
③ 无显式条目时保持既有超时推断（回归）；
④ 收尾重建（finalize_failure_info）不把显式归因洗回关键词推断。
"""
import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.domains.runtime.agents import failure_info as fi  # noqa: E402
from src.domains.runtime.engine import delivery_verify as dv  # noqa: E402

REASON = "A2A 进入的 coding 任务在 Issue #7434 无关联 PR（零交付）"


def _entry():
    return dv.delivery_unverified_error_entry(
        {"delivered": False, "code": "zero_delivery", "reason": REASON,
         "retryable": False, "next_step": "补建关联 PR"}, "coding-cli-1")


def test_delivery_entry_carries_attribution_metadata():
    entry = _entry()
    assert entry["phase"] == "completion_gate"
    assert entry["error_type"] == "DeliveryVerificationUnverified"
    assert entry["error_code"] == "CODING_DELIVERY_UNVERIFIED"
    assert entry["message"] == REASON


def test_explicit_entry_wins_over_timeout_text():
    info = fi.failure_info_for_exit(
        [_entry()], "已修复上游请求超时问题，仍未创建 PR", 1)
    assert info["phase"] == "completion_gate"
    assert info["phase_label"] == "完成校验阶段"
    assert info["error_type"] == "DeliveryVerificationUnverified"
    assert info["error_code"] == "CODING_DELIVERY_UNVERIFIED"
    assert info["message"] == REASON
    assert info["message"] != "已修复上游请求超时问题，仍未创建 PR"


def test_without_explicit_entry_timeout_text_still_infers_timeout():
    info = fi.failure_info_for_exit(["upstream timeout"], "请求超时", 1)
    assert info["phase"] == "timeout"
    assert info["error_type"] == "TimeoutError"


def test_completion_gate_cause_maps_to_delivery_verification():
    info = fi.failure_info_for_exit(None, "", 1, cause="completion_gate")
    assert info["phase"] == "completion_gate"
    assert info["phase_label"] == "完成校验阶段"
    assert info["error_type"] == "DeliveryVerificationUnverified"


def test_finalize_keeps_explicit_attribution():
    info = fi.failure_info_for_exit(
        [_entry()], "已修复上游请求超时问题", 1)
    finalized = fi.finalize_failure_info(info, result="已修复上游请求超时问题", exit_code=1)
    assert finalized["phase"] == "completion_gate"
    assert finalized["phase_label"] == "完成校验阶段"
    assert finalized["error_type"] == "DeliveryVerificationUnverified"
    assert finalized["error_code"] == "CODING_DELIVERY_UNVERIFIED"
    assert finalized["message"] == REASON
