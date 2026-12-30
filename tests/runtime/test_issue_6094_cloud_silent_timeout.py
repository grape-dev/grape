"""Issue #6094：云沙箱静默窗口解析 + 误归因修正回归。

覆盖 Spec Acceptance Criteria：
- AC1/AC4：云沙箱分支不再固定 300s，默认按 timeout_policy 档位解析（>=600s）；
- AC2：任务级 AGENT_SILENT_WINDOW=700 覆盖生效；
- AC3：静默超时上报文本归因为 task_timeout，不再无条件兜底 sandbox_evict；
- AC4：失败文案携带实际生效窗口与档位。

QA 第二轮整改（PR #3059 复审意见）：
- F2（REQ-D16）：静默超时 cause 来自结构化登记（done dict 机器字段 →
  register_result_term_cause 转登记），文案推断仅最后兜底、只认强超时签名，
  无关 timeout 文案（connection timeout 等）不误归因，推断路径显式标注降级；
- F3：stream_agent 与云沙箱分支共用 _resolve_cloud_silent_window 单一实现；
- F4：显式 AGENT_SILENT_WINDOW 非法值经 _positive_float 归一回落，不再抛
  未捕获 ValueError。
"""
import inspect
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _clear_env(monkeypatch):
    for key in ("AGENT_SILENT_WINDOW", "RUNTIME_TIMEOUT_TIER",
                "RUNTIME_TASK_TIMEOUT"):
        monkeypatch.delenv(key, raising=False)


class TestCloudSilentWindowResolution:
    """executor._resolve_cloud_silent_window 的优先级与默认值。"""

    def test_default_is_policy_not_hardcoded_300(self, monkeypatch):
        from src.domains.runtime.agents.executor import _resolve_cloud_silent_window
        _clear_env(monkeypatch)
        window, tier = _resolve_cloud_silent_window({}, 600)
        assert window >= 600, f"默认窗口不应再是 300s，实际 {window}"
        assert tier == "standard"

    def test_task_env_window_700_wins(self, monkeypatch):
        from src.domains.runtime.agents.executor import _resolve_cloud_silent_window
        _clear_env(monkeypatch)
        window, _tier = _resolve_cloud_silent_window(
            {"AGENT_SILENT_WINDOW": "700"}, 600)
        assert window == 700.0

    def test_process_env_window_fallback(self, monkeypatch):
        from src.domains.runtime.agents.executor import _resolve_cloud_silent_window
        _clear_env(monkeypatch)
        monkeypatch.setenv("AGENT_SILENT_WINDOW", "900")
        window, _tier = _resolve_cloud_silent_window({}, 600)
        assert window == 900.0

    def test_max_tier_raises_window(self, monkeypatch):
        from src.domains.runtime.agents.executor import _resolve_cloud_silent_window
        _clear_env(monkeypatch)
        window, tier = _resolve_cloud_silent_window(
            {"RUNTIME_TIMEOUT_TIER": "max"}, 7200)
        assert tier == "max"
        assert window == 2400.0

    def test_explicit_window_not_multiplied_by_tier(self, monkeypatch):
        from src.domains.runtime.agents.executor import _resolve_cloud_silent_window
        _clear_env(monkeypatch)
        window, tier = _resolve_cloud_silent_window(
            {"AGENT_SILENT_WINDOW": "700", "RUNTIME_TIMEOUT_TIER": "max"}, 600)
        assert window == 700.0
        assert tier == "max"


class TestCloudSilentFailureText:
    def test_failure_text_keeps_effective_window_and_tier(self, monkeypatch):
        from src.domains.runtime.agents.executor import _cloud_silent_timeout_text
        text = _cloud_silent_timeout_text(700.0, "max")
        assert "silent timeout after 700s" in text
        assert "tier=max" in text


class TestCloudBranchSource:
    """源级守卫：云沙箱分支已接线解析函数且不再硬编码 300。"""

    def test_no_hardcoded_silent_timeout(self):
        from src.domains.runtime.agents import executor as ex
        src = inspect.getsource(ex._run_cloud_sandbox)
        assert "_SILENT_TIMEOUT = 300" not in src
        assert "_resolve_cloud_silent_window(" in src
        assert "_cloud_silent_timeout_text(" in src


class TestTermCauseAttribution:
    """agent.task_term_cause_report_prefix：timeout 线索优先推断 task_timeout。"""

    def test_cloud_silent_timeout_inferred_as_task_timeout(self):
        from src.domains.runtime.engine import agent as ag
        prefix = ag.task_term_cause_report_prefix(
            "t_6094_a", -1, "",
            ["silent timeout after 700s (tier=max)"])
        assert "cause=task_timeout" in prefix
        assert "cause=sandbox_evict" not in prefix

    def test_timeout_hint_in_text_inferred_as_task_timeout(self):
        from src.domains.runtime.engine import agent as ag
        prefix = ag.task_term_cause_report_prefix(
            "t_6094_b", -1, "task timed out after 7200s", [])
        assert "cause=task_timeout" in prefix

    def test_no_timeout_clue_falls_back_unknown_termination(self):
        from src.domains.runtime.engine import agent as ag
        prefix = ag.task_term_cause_report_prefix(
            "t_6094_c", -15, "", ["engine stack overflow"])
        assert "cause=unknown_termination" in prefix
        assert "cause=sandbox_evict" not in prefix

    def test_registered_cause_wins_over_inference(self):
        from src.domains.runtime.engine import agent as ag
        ag.record_task_term_cause("t_6094_d", "user_cancel", "server 410")
        prefix = ag.task_term_cause_report_prefix(
            "t_6094_d", -15, "", ["silent timeout after 700s"])
        assert "cause=user_cancel" in prefix
        assert "cause=task_timeout" not in prefix


class TestInferenceDegradedMarking:
    """F2：文案推断路径显式标注降级；结构化登记不标注。"""

    def test_text_inference_marked_as_degraded(self):
        from src.domains.runtime.engine import agent as ag
        prefix = ag.task_term_cause_report_prefix(
            "t_6094_j", -15, "", ["task timed out after 7200s"])
        assert "cause=task_timeout" in prefix
        assert "(inferred from error text)" in prefix

    def test_registered_cause_not_marked_as_inferred(self):
        from src.domains.runtime.engine import agent as ag
        ag.record_task_term_cause("t_6094_k", "task_timeout", "watchdog 7200s")
        prefix = ag.task_term_cause_report_prefix(
            "t_6094_k", -15, "", [])
        assert "cause=task_timeout" in prefix
        assert "(inferred from error text)" not in prefix


class TestStructuredTermCause:
    """F2：done dict 机器字段 → 结构化登记优先消费，文案推断退为最后兜底。"""

    def test_result_term_cause_field_registers_structured_cause(self):
        from src.domains.runtime.engine import agent as ag
        ag._task_term_causes.pop("t_6094_e", None)
        ag.register_result_term_cause("t_6094_e", {
            "exit_code": -1, "term_cause": "task_timeout",
            "term_cause_detail": "cloud sandbox silent window 700s (tier=max)"})
        prefix = ag.task_term_cause_report_prefix(
            "t_6094_e", -1, "", ["silent timeout after 700s (tier=max)"])
        assert "cause=task_timeout" in prefix
        assert "cloud sandbox silent window 700s" in prefix
        assert "(inferred from error text)" not in prefix

    def test_result_term_cause_ignored_for_nonnegative_exit(self):
        from src.domains.runtime.engine import agent as ag
        ag.register_result_term_cause(
            "t_6094_f", {"exit_code": 0, "term_cause": "task_timeout"})
        assert "t_6094_f" not in ag._task_term_causes

    def test_result_term_cause_invalid_label_ignored(self):
        from src.domains.runtime.engine import agent as ag
        ag.register_result_term_cause(
            "t_6094_g", {"exit_code": -1, "term_cause": "made_up"})
        assert "t_6094_g" not in ag._task_term_causes

    def test_result_term_cause_non_dict_ignored(self):
        from src.domains.runtime.engine import agent as ag
        ag.register_result_term_cause("t_6094_g2", None)
        ag.register_result_term_cause("t_6094_g2", "exit=-1")
        assert "t_6094_g2" not in ag._task_term_causes

    def test_existing_registration_not_overridden_by_result_field(self):
        from src.domains.runtime.engine import agent as ag
        ag._task_term_causes.pop("t_6094_h", None)
        ag.record_task_term_cause("t_6094_h", "user_cancel", "server 410")
        ag.register_result_term_cause(
            "t_6094_h", {"exit_code": -1, "term_cause": "task_timeout"})
        prefix = ag.task_term_cause_report_prefix("t_6094_h", -15, "", [])
        assert "cause=user_cancel" in prefix
        assert "cause=task_timeout" not in prefix

    def test_unrelated_timeout_text_not_misattributed(self):
        """F2 验收：无关 timeout 文案（连接/RPC 超时）不误归因 task_timeout。"""
        from src.domains.runtime.engine import agent as ag
        prefix = ag.task_term_cause_report_prefix(
            "t_6094_i", -1, "", ["connection timeout to upstream rpc"])
        assert "cause=task_timeout" not in prefix
        assert "cause=unknown_termination" in prefix

    def test_weak_timeout_word_alone_not_task_timeout(self):
        from src.domains.runtime.engine import agent as ag
        prefix = ag.task_term_cause_report_prefix(
            "t_6094_i2", -1, "upstream rpc timeout, retry later", [])
        assert "cause=task_timeout" not in prefix
        assert "cause=unknown_termination" in prefix

    def test_strong_timeout_signature_still_inferred(self):
        """强超时签名（watchdog/云沙箱文案）在无登记时仍可兜底归因。"""
        from src.domains.runtime.engine import agent as ag
        prefix = ag.task_term_cause_report_prefix(
            "t_6094_i3", -15, "task timed out after 7200s", [])
        assert "cause=task_timeout" in prefix
        assert "(inferred from error text)" in prefix

    def test_result_field_survives_garbage_error_text(self):
        """机器字段存在时，乱文案不干扰结构化归因（生产主路径）。"""
        from src.domains.runtime.engine import agent as ag
        ag._task_term_causes.pop("t_6094_l", None)
        ag.register_result_term_cause("t_6094_l", {
            "exit_code": -1, "term_cause": "task_timeout",
            "term_cause_detail": "cloud sandbox silent window 700s (tier=max)"})
        prefix = ag.task_term_cause_report_prefix(
            "t_6094_l", -1, "", ["connection timeout to upstream rpc"])
        assert "cause=task_timeout" in prefix


class TestCloudTermCauseMachineField:
    """F2 生产侧源级守卫：云沙箱静默超时终止点 done dict 携带机器字段。"""

    def test_silent_timeout_done_carries_term_cause_field(self):
        from src.domains.runtime.agents import executor as ex
        src = inspect.getsource(ex._run_cloud_sandbox)
        assert '"term_cause": "task_timeout"' in src
        assert "term_cause_detail" in src


class TestSharedResolutionSource:
    """F3 源级守卫：stream_agent 实现体与云沙箱分支共用同一解析实现。"""

    def test_stream_agent_consumes_shared_resolver(self):
        from src.domains.runtime.agents import executor as ex
        # stream_agent 是薄 wrapper，窗口解析实现体在 _run_once_stream（dev 分层拆分）
        src = inspect.getsource(ex._run_once_stream)
        assert "_resolve_cloud_silent_window(" in src
        # 内联副本特征（策略解析直调取窗口）不再出现在实现体源码中
        assert "_policy = _tp.resolve_policy(env=env)" not in src

    def test_both_paths_reference_single_resolver(self):
        from src.domains.runtime.agents import executor as ex
        cloud_src = inspect.getsource(ex._run_cloud_sandbox)
        stream_src = inspect.getsource(ex._run_once_stream)
        assert "_resolve_cloud_silent_window(" in cloud_src
        assert "_resolve_cloud_silent_window(" in stream_src


class TestExplicitWindowRobustness:
    """F4：显式 AGENT_SILENT_WINDOW 非法值不再抛未捕获 ValueError。"""

    def test_explicit_window_non_numeric_falls_back_to_policy(self, monkeypatch):
        from src.domains.runtime.agents.executor import _resolve_cloud_silent_window
        _clear_env(monkeypatch)
        window, tier = _resolve_cloud_silent_window(
            {"AGENT_SILENT_WINDOW": "not-a-number"}, 600)
        assert window >= 600, "非法显式值应回落策略派生窗口，而非抛 ValueError"
        assert tier == "standard"

    def test_explicit_window_negative_falls_back_to_policy(self, monkeypatch):
        from src.domains.runtime.agents.executor import _resolve_cloud_silent_window
        _clear_env(monkeypatch)
        window, _ = _resolve_cloud_silent_window(
            {"AGENT_SILENT_WINDOW": "-5"}, 600)
        assert window >= 600

    def test_explicit_window_valid_still_wins(self, monkeypatch):
        from src.domains.runtime.agents.executor import _resolve_cloud_silent_window
        _clear_env(monkeypatch)
        window, _ = _resolve_cloud_silent_window(
            {"AGENT_SILENT_WINDOW": "700"}, 600)
        assert window == 700.0
