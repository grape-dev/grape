"""Issue #4448：SIGTERM(-15) 终止原因采集 — cause 标签体系 + worker 侧登记。

覆盖（对应 Spec 验收标准）：
① failure_info.py cause 三函数：build_term_cause_text 构造 / parse_term_cause 解析 /
   infer_term_cause 推断（负数 exit 无线索 → unknown_termination 兜底，Issue #5432）；
② failure_info_for_exit 带 cause 细化 phase/error_type/message；无 cause 标签时保持
   #3433 既有行为（terminated / ProcessKilled）；
③ agent.py worker 侧终止点登记（record/take/上报前缀构造）；
④ done(exit<0) 三路径 cause 可区分：user_cancel / task_timeout / unknown_termination
   （sandbox_evict 只在有平台驱逐证据时出现）。
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


# ── ① failure_info cause 三函数 ───────────────────────────────────────

class TestTermCauseHelpers:
    def test_build_term_cause_text_sigterm(self):
        from src.domains.runtime.agents.failure_info import build_term_cause_text
        text = build_term_cause_text("user_cancel", -15)
        assert "cause=user_cancel" in text
        assert "SIGTERM" in text
        assert "exit_code=-15" in text

    def test_build_term_cause_text_sigkill(self):
        from src.domains.runtime.agents.failure_info import build_term_cause_text
        text = build_term_cause_text("sandbox_evict", -9)
        assert "cause=sandbox_evict" in text
        assert "SIGKILL" in text
        assert "exit_code=-9" in text

    def test_build_term_cause_text_unknown_cause_kept_verbatim(self):
        from src.domains.runtime.agents.failure_info import build_term_cause_text
        text = build_term_cause_text("engine_crash", -15)
        assert "cause=engine_crash" in text

    def test_parse_term_cause_explicit_label(self):
        from src.domains.runtime.agents.failure_info import parse_term_cause
        assert parse_term_cause(
            "SIGTERM(cause=task_timeout) exit_code=-15 | task aborted") == "task_timeout"
        assert parse_term_cause("killed_by=SIGTERM (cause=sandbox_evict)") == "sandbox_evict"

    def test_parse_term_cause_no_label_returns_empty(self):
        from src.domains.runtime.agents.failure_info import parse_term_cause
        # 严格模式：无显式 cause= 标签不瞎猜（#3433 既有断言依赖此行为）
        assert parse_term_cause("进程被 SIGKILL 终止") == ""
        assert parse_term_cause("killed by signal 9") == ""
        assert parse_term_cause("") == ""

    def test_parse_term_cause_invalid_label_returns_empty(self):
        from src.domains.runtime.agents.failure_info import parse_term_cause
        assert parse_term_cause("cause=not_a_known_cause") == ""

    def test_infer_term_cause_prefers_explicit_label(self):
        from src.domains.runtime.agents.failure_info import infer_term_cause
        assert infer_term_cause(-15, "SIGTERM(cause=user_cancel) exit_code=-15") == "user_cancel"

    def test_infer_term_cause_negative_exit_defaults_unknown_termination(self):
        from src.domains.runtime.agents.failure_info import infer_term_cause
        # Issue #5432：worker 未登记 + 文本无线索 → 不再断言沙箱驱逐，落 unknown_termination
        assert infer_term_cause(-15, "") == "unknown_termination"
        assert infer_term_cause(-9, "engine exit_code=-9, errors: ") == "unknown_termination"

    def test_infer_term_cause_timeout_and_shutdown_hints(self):
        from src.domains.runtime.agents.failure_info import infer_term_cause
        assert infer_term_cause(-15, "task timed out after 7200s") == "task_timeout"
        assert infer_term_cause(-15, "worker daemon shutdown cleanup") == "daemon_shutdown"
        assert infer_term_cause(-15, "user cancelled the task") == "user_cancel"

    def test_infer_term_cause_non_negative_exit_returns_empty(self):
        from src.domains.runtime.agents.failure_info import infer_term_cause
        assert infer_term_cause(1, "boom") == ""
        assert infer_term_cause(0, "") == ""
        assert infer_term_cause(None, "") == ""


# ── ② failure_info_for_exit cause 细化 + #3433 行为保护 ─────────────────

class TestFailureInfoForExitCause:
    def test_user_cancel_refines_phase_and_error_type(self):
        from src.domains.runtime.agents.failure_info import failure_info_for_exit
        fi = failure_info_for_exit(None, "", -15, cause="user_cancel")
        assert fi["phase"] == "cancelled"
        assert fi["error_type"] == "CancelledByUser"
        assert "cause=user_cancel" in fi["message"]
        assert "-15" in fi["message"]

    def test_task_timeout_refines_to_timeout(self):
        from src.domains.runtime.agents.failure_info import failure_info_for_exit
        fi = failure_info_for_exit(None, "", -15, cause="task_timeout")
        assert fi["phase"] == "timeout"
        assert fi["error_type"] == "TimeoutError"
        assert "cause=task_timeout" in fi["message"]

    def test_sandbox_evict_refines_to_terminated_sandbox(self):
        from src.domains.runtime.agents.failure_info import failure_info_for_exit
        fi = failure_info_for_exit(None, "", -15, cause="sandbox_evict")
        assert fi["phase"] == "terminated"
        assert fi["error_type"] == "SandboxEvicted"
        assert "cause=sandbox_evict" in fi["message"]

    def test_engine_crash_and_daemon_shutdown_labels(self):
        from src.domains.runtime.agents.failure_info import failure_info_for_exit
        assert failure_info_for_exit(None, "", -15, cause="engine_crash")["error_type"] == "EngineCrash"
        assert failure_info_for_exit(None, "", -15,
                                    cause="daemon_shutdown")["error_type"] == "DaemonShutdown"

    def test_cause_parsed_from_message_when_not_passed(self):
        from src.domains.runtime.agents.failure_info import failure_info_for_exit
        fi = failure_info_for_exit(
            None, "SIGTERM(cause=user_cancel) exit_code=-15 | no output", -15)
        assert fi["phase"] == "cancelled"
        assert fi["error_type"] == "CancelledByUser"

    def test_no_label_keeps_3433_terminated_processkilled(self):
        """#3433 回归保护：无 cause 标签 → 保持既有 terminated / ProcessKilled。"""
        from src.domains.runtime.agents.failure_info import failure_info_for_exit
        killed = failure_info_for_exit(["killed"], "进程被 kill", -9)
        assert killed["phase"] == "terminated"
        assert killed["error_type"] == "ProcessKilled"

    def test_no_label_sigterm_text_still_processkilled(self):
        from src.domains.runtime.agents.failure_info import failure_info_for_exit
        fi = failure_info_for_exit(["killed by signal 9"], "进程被 SIGKILL 终止", -9)
        assert fi["phase"] == "terminated"
        assert fi["error_type"] == "ProcessKilled"

    def test_fake_completion_untouched_by_cause(self):
        from src.domains.runtime.agents.failure_info import failure_info_for_exit
        fake = failure_info_for_exit([], "无可信产出", 0, fake_completion=True)
        assert fake["phase"] == "completion_gate"
        assert fake["error_type"] == "FakeCompletion"

    def test_for_stream_failed_with_cause_label(self):
        from src.domains.runtime.agents.failure_info import failure_info_for_stream
        fi = failure_info_for_stream(
            "failed", [], "SIGTERM(cause=task_timeout) exit_code=-15 | ", -15)
        assert fi["phase"] == "timeout"
        assert fi["error_type"] == "TimeoutError"

    def test_for_stream_non_failed_still_none(self):
        from src.domains.runtime.agents.failure_info import failure_info_for_stream
        assert failure_info_for_stream("completed", [], "ok", 0) is None
        assert failure_info_for_stream("cancelled", [], "cancelled", -1) is None


# ── ③ agent.py worker 侧终止点登记 ─────────────────────────────────────

class TestWorkerTermCauseRegistry:
    def test_record_and_take_roundtrip(self):
        from src.domains.runtime.engine import agent as ag
        ag.record_task_term_cause("t_x", "user_cancel", "cancel by user")
        rec = ag.take_task_term_cause("t_x")
        assert rec["cause"] == "user_cancel"
        assert "cancel" in rec["detail"]
        # take 后登记清除（一次消费，防跨任务陈旧泄漏）
        assert ag.take_task_term_cause("t_x") is None

    def test_take_unknown_returns_none(self):
        from src.domains.runtime.engine import agent as ag
        assert ag.take_task_term_cause("t_never") is None

    def test_record_overwrites_latest_wins(self):
        from src.domains.runtime.engine import agent as ag
        ag.record_task_term_cause("t_y", "user_cancel")
        ag.record_task_term_cause("t_y", "task_timeout", "second")
        assert ag.take_task_term_cause("t_y")["cause"] == "task_timeout"

    def test_record_invalid_cause_rejected(self):
        from src.domains.runtime.engine import agent as ag
        ag.record_task_term_cause("t_z", "not_a_cause")
        assert ag.take_task_term_cause("t_z") is None


# ── ④ done(exit<0) 上报前缀：三路径 cause 可区分 ──────────────────────

class TestDoneReportCausePrefix:
    """task_term_cause_report_prefix / apply_term_cause_to_report。"""

    def test_registered_user_cancel(self):
        from src.domains.runtime.engine import agent as ag
        ag.record_task_term_cause("t_c1", "user_cancel", "server 410 gone")
        prefix = ag.task_term_cause_report_prefix("t_c1", -15, "", [])
        assert "cause=user_cancel" in prefix
        assert "SIGTERM" in prefix
        assert "exit_code=-15" in prefix
        assert ag.take_task_term_cause("t_c1") is None  # 前缀构造即消费登记

    def test_registered_task_timeout(self):
        from src.domains.runtime.engine import agent as ag
        ag.record_task_term_cause("t_c2", "task_timeout", "watchdog 7200s")
        prefix = ag.task_term_cause_report_prefix("t_c2", -15, "", [])
        assert "cause=task_timeout" in prefix

    def test_unregistered_negative_exit_defaults_unknown_termination(self):
        from src.domains.runtime.engine import agent as ag
        prefix = ag.task_term_cause_report_prefix("t_c3", -15, "", [])
        assert "cause=unknown_termination" in prefix
        assert "SIGTERM" in prefix

    def test_sigkill_signal_name(self):
        from src.domains.runtime.engine import agent as ag
        prefix = ag.task_term_cause_report_prefix("t_c4", -9, "", [])
        assert "SIGKILL" in prefix
        assert "cause=unknown_termination" in prefix

    def test_positive_exit_no_prefix(self):
        from src.domains.runtime.engine import agent as ag
        assert ag.task_term_cause_report_prefix("t_c5", 1, "boom", []) == ""
        assert ag.task_term_cause_report_prefix("t_c6", 0, "ok", []) == ""

    def test_positive_exit_consumes_stale_registration(self):
        """防泄漏：超时重试后成功（exit=0）的陈旧登记必须被消费清理。"""
        from src.domains.runtime.engine import agent as ag
        ag.record_task_term_cause("t_c7", "task_timeout")
        assert ag.task_term_cause_report_prefix("t_c7", 0, "ok", []) == ""
        assert ag.take_task_term_cause("t_c7") is None

    def test_existing_cause_label_not_duplicated(self):
        from src.domains.runtime.engine import agent as ag
        text = "SIGTERM(cause=user_cancel) exit_code=-15 | partial output"
        prefix = ag.task_term_cause_report_prefix("t_c8", -15, text, [])
        assert prefix == ""  # 文本已带 cause 标签 → 不重复前缀

    def test_engine_errors_attached_when_no_text(self):
        from src.domains.runtime.engine import agent as ag
        prefix = ag.task_term_cause_report_prefix("t_c9", -15, "",
                                                  ["engine stack overflow"])
        assert "cause=unknown_termination" in prefix
        assert "engine stack overflow" in prefix

    def test_apply_prefix_joins_with_pipe(self):
        from src.domains.runtime.engine import agent as ag
        ag.record_task_term_cause("t_ca", "user_cancel")
        _out = ag.apply_term_cause_to_report("t_ca", -15, "engine partial result", [])
        assert _out.startswith("SIGTERM(cause=user_cancel)")
        assert "exit_code=-15" in _out
        assert "engine partial result" in _out
        assert ag.take_task_term_cause("t_ca") is None

    def test_apply_prefix_to_empty_text_yields_cause_only(self):
        from src.domains.runtime.engine import agent as ag
        _out = ag.apply_term_cause_to_report("t_cb", -15, "", ["e1", "e2"])
        assert "cause=unknown_termination" in _out
        assert "e1" in _out and "e2" in _out

    def test_apply_prefix_positive_exit_unchanged(self):
        from src.domains.runtime.engine import agent as ag
        assert ag.apply_term_cause_to_report("t_cc", 1, "engine errors: x", []) == \
            "engine errors: x"
