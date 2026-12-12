"""Issue #4446：`grape_release_guard_blocked_total{branch}` 指标与 RELEASE_GUARD_ALERT 告警。

锁定三件事：
1. 拦截计数按 branch（target/anchor/title/related）分桶，未知因由归 other（标签基数有界）；
2. install 幂等、未安装时 observe 是 no-op（kernel 不依赖 domains，注册在 insight）；
3. 滑动窗口（默认 15min）超阈值打 ERROR 结构化日志，阈值可经环境变量配置。
"""
from types import SimpleNamespace

import pytest
from prometheus_client import CollectorRegistry

from src.kernel import release_guard_metrics as rgm


class _LogSpy:
    def __init__(self):
        self.messages = []

    def error(self, msg, *a, **k):
        self.messages.append(("ERROR", str(msg)))

    def info(self, msg, *a, **k):
        self.messages.append(("INFO", str(msg)))

    def warning(self, msg, *a, **k):
        self.messages.append(("WARNING", str(msg)))

    def debug(self, msg, *a, **k):
        self.messages.append(("DEBUG", str(msg)))


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    rgm.reset_installs()
    rgm.reset_window()
    monkeypatch.delenv(rgm.ALERT_THRESHOLD_ENV, raising=False)
    yield
    rgm.reset_installs()
    rgm.reset_window()


def _sample(registry, branch):
    return registry.get_sample_value(rgm.BLOCKED_TOTAL_METRIC, {"branch": branch})


def test_metric_name_is_contract_name():
    assert rgm.BLOCKED_TOTAL_METRIC == "grape_release_guard_blocked_total"
    assert rgm.BRANCHES == ("target", "anchor", "title", "related")


def test_install_is_idempotent_per_registry():
    reg = CollectorRegistry()
    assert rgm.install(reg) is True
    assert rgm.install(reg) is False
    other = CollectorRegistry()
    assert rgm.install(other) is True


def test_observe_before_install_is_noop():
    # 未安装（worker 进程 / 未启动 insight observability）：计数不落，窗口仍可用
    assert _sample(CollectorRegistry(), "target") is None
    result = rgm.observe_blocked("target", operation="issues comment #1")
    assert result["branch"] == "target"
    assert result["window_count"] == 1
    assert result["alert"] is False


def test_observe_counts_each_branch_separately():
    reg = CollectorRegistry()
    rgm.install(reg)
    for branch in ("target", "anchor", "title", "related"):
        rgm.observe_blocked(branch, operation="issues update #1")
    for branch in ("target", "anchor", "title", "related"):
        assert _sample(reg, branch) == 1.0, branch
    rgm.observe_blocked("target")
    assert _sample(reg, "target") == 2.0


def test_unknown_branch_folds_into_other():
    reg = CollectorRegistry()
    rgm.install(reg)
    assert rgm.observe_blocked("brand-new-reason")["branch"] == "other"
    assert _sample(reg, "other") == 1.0
    assert _sample(reg, "target") is None


def test_observation_survives_multiple_registries():
    reg_a, reg_b = CollectorRegistry(), CollectorRegistry()
    rgm.install(reg_a)
    rgm.install(reg_b)
    rgm.observe_blocked("anchor")
    assert _sample(reg_a, "anchor") == 1.0
    assert _sample(reg_b, "anchor") == 1.0


def test_alert_fires_when_window_exceeds_threshold(monkeypatch):
    spy = _LogSpy()
    monkeypatch.setattr("src.kernel.config.log", spy)
    monkeypatch.setenv(rgm.ALERT_THRESHOLD_ENV, "2")
    assert rgm.alert_threshold() == 2

    # Issue #6690：告警窗口按 (branch, operation) 分桶——同桶三次越阈。
    assert rgm.observe_blocked("target", operation="issues comment #4447")["alert"] is False
    assert rgm.observe_blocked("target", operation="issues comment #4447")["alert"] is False
    fired = rgm.observe_blocked("target", operation="issues comment #4447")
    assert fired["alert"] is True
    assert fired["window_count"] == 3
    assert any(level == "ERROR" and rgm._ALERT_LOG_TAG in msg for level, msg in spy.messages)
    assert any("issues comment #4447" in msg for _, msg in spy.messages)


def test_threshold_env_is_clamped_and_defaulted(monkeypatch):
    assert rgm.alert_threshold() == rgm.DEFAULT_ALERT_THRESHOLD
    monkeypatch.setenv(rgm.ALERT_THRESHOLD_ENV, "not-a-number")
    assert rgm.alert_threshold() == rgm.DEFAULT_ALERT_THRESHOLD
    monkeypatch.setenv(rgm.ALERT_THRESHOLD_ENV, "0")
    assert rgm.alert_threshold() == 1
    monkeypatch.setenv(rgm.ALERT_THRESHOLD_ENV, "999999999")
    assert rgm.alert_threshold() == rgm._MAX_THRESHOLD


def test_window_drops_entries_older_than_window(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(rgm, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    rgm.observe_blocked("target")
    rgm.observe_blocked("target")
    assert rgm.window_count() == 2
    # 15min + 1s 后窗口内应为空（旧计数出窗）
    clock[0] += rgm.DEFAULT_WINDOW_SECONDS + 1
    assert rgm.window_count() == 0
    rgm.observe_blocked("anchor")
    assert rgm.window_count("anchor") == 1
    assert rgm.window_count() == 1


def test_custom_threshold_argument_overrides_env(monkeypatch):
    monkeypatch.setenv(rgm.ALERT_THRESHOLD_ENV, "100")
    assert rgm.observe_blocked("title", threshold=1)["alert"] is False
    assert rgm.observe_blocked("title", threshold=1)["alert"] is True


def test_reset_window_clears_counts():
    rgm.observe_blocked("target")
    rgm.observe_blocked("related")
    assert rgm.window_count() == 2
    rgm.reset_window()
    assert rgm.window_count() == 0
    assert rgm.window_count("target") == 0


def test_insight_observability_registers_collector():
    """注册点必须在 insight observability（否则 /metrics 看不到该指标）。"""
    import inspect

    from src.domains.insight import observability

    src = inspect.getsource(observability)
    assert "release_guard_metrics" in src
    assert "_install_release_guard_metrics(registry)" in src


# ---------- Issue #6690：告警按 (branch, operation) 窗口级去重 ----------

def test_single_error_per_window_despite_repeated_blocks(monkeypatch):
    """连续 N>threshold 次拦截，同窗口 ERROR 恒为 1 条，计数作字段。"""
    spy = _LogSpy()
    monkeypatch.setattr("src.kernel.config.log", spy)
    monkeypatch.setenv(rgm.ALERT_THRESHOLD_ENV, "2")

    results = [rgm.observe_blocked("target", operation="issues comment #999999",
                                   operation_kind="issues_comment", target_ident="999999")
               for _ in range(13)]
    assert all(r["alert"] is False for r in results[3:])  # 只有首次越阈那次为 True
    errors = [msg for level, msg in spy.messages
              if level == "ERROR" and rgm._ALERT_LOG_TAG in msg]
    assert len(errors) == 1
    assert "window_count=3" in errors[0] and "issues_comment" in errors[0]
    assert "target_ident=999999" in errors[0]
    # 同窗口后续拦截仅以 INFO 采样更新计数字段，不再重复 ERROR。
    infos = [msg for level, msg in spy.messages
             if level == "INFO" and rgm._ALERT_LOG_TAG in msg]
    assert infos and "window_count=13" in infos[-1]


def test_operation_windows_are_isolated(monkeypatch):
    """一处 operation 刷屏不再连带其他 operation 报警（进程级单窗口缺陷）。"""
    spy = _LogSpy()
    monkeypatch.setattr("src.kernel.config.log", spy)
    monkeypatch.setenv(rgm.ALERT_THRESHOLD_ENV, "2")

    for _ in range(5):
        rgm.observe_blocked("target", operation="issues comment #999999",
                            operation_kind="issues_comment")
    assert rgm.observe_blocked("related", operation="pulls update #1053",
                              operation_kind="pulls_update")["alert"] is False
    errors = [msg for level, msg in spy.messages
              if level == "ERROR" and rgm._ALERT_LOG_TAG in msg]
    assert len(errors) == 1 and "issues_comment" in errors[0]


def test_window_roll_reenables_alert(monkeypatch):
    """窗口滚动（事件全部出窗）后分桶去重状态清零，可再次告警。"""
    spy = _LogSpy()
    monkeypatch.setattr("src.kernel.config.log", spy)
    monkeypatch.setenv(rgm.ALERT_THRESHOLD_ENV, "1")
    clock = [1000.0]
    monkeypatch.setattr(rgm, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    for _ in range(3):
        rgm.observe_blocked("target", operation_kind="issues_comment")
    assert len([m for l, m in spy.messages if l == "ERROR"]) == 1
    clock[0] += rgm.DEFAULT_WINDOW_SECONDS + 1
    for _ in range(2):
        rgm.observe_blocked("target", operation_kind="issues_comment")
    assert len([m for l, m in spy.messages if l == "ERROR"]) == 2


def test_operation_key_prefers_kind_over_free_text():
    assert rgm._operation_key("pulls_update", "pulls update #1053") == "pulls_update"
    assert rgm._operation_key("", "issues comment #4447") == "issues_comment"
    assert rgm._operation_key("", "") == ""
    assert rgm._operation_key("", "pulls create") == "pulls_create"