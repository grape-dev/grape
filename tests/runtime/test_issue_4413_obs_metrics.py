# -*- coding: utf-8 -*-
"""Issue #4413 S6：OBS 失败/时延指标（可安装收集器 + /metrics 暴露）。

验证点：
  1. `install` 按 registry 幂等；未安装时 observe_* 为 no-op 不抛；
  2. 失败计数按 (op,status,kind) 分标签累计；时延直方图 `_count` = 请求总数（失败率分母）；
  3. 标签归一：未登记 op → other、kind 空 → error、status 非码 → 0/other，避免基数膨胀；
  4. 主 registry（insight 域 /metrics）确实注册了该指标名。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

import pytest  # noqa: E402
from prometheus_client import CollectorRegistry  # noqa: E402

import src.kernel.obs_metrics as m  # noqa: E402


@pytest.fixture
def clean_installs(monkeypatch):
    """隔离 `_INSTALLS` 全局状态（模块级单例，避免跨用例串味）。"""
    monkeypatch.setattr(m, "_INSTALLS", [])
    return m


class TestInstall:
    def test_idempotent_per_registry(self, clean_installs):
        reg = CollectorRegistry()
        assert m.install(reg) is True
        assert m.install(reg) is False
        assert m.install(CollectorRegistry()) is True

    def test_observe_is_noop_without_install(self, clean_installs):
        # 未安装（worker 进程不暴露 /metrics）时不得抛
        m.observe_failure("put", 403, "denied")
        m.observe_duration("put", 0.1)


class TestSamples:
    def test_failure_counter_labels(self, clean_installs):
        reg = CollectorRegistry()
        m.install(reg)
        m.observe_failure("put", 403, "denied")
        m.observe_failure("put", 403, "denied")
        m.observe_failure("get", 500, "upstream")
        assert reg.get_sample_value(m.FAILURES_METRIC,
                                    {"op": "put", "status": "403", "kind": "denied"}) == 2.0
        assert reg.get_sample_value(m.FAILURES_METRIC,
                                    {"op": "get", "status": "500", "kind": "upstream"}) == 1.0

    def test_duration_count_is_request_total(self, clean_installs):
        """失败率分母口径：每个 op 无论成败都计时，_count 即请求总数。"""
        reg = CollectorRegistry()
        m.install(reg)
        m.observe_duration("put", 0.2)   # 成功请求
        m.observe_duration("put", 0.3)   # 成功请求
        m.observe_failure("put", 403, "denied")
        m.observe_duration("put", 0.4)   # 失败请求同样计入分母
        assert reg.get_sample_value(f"{m.DURATION_METRIC}_count", {"op": "put"}) == 3.0
        assert reg.get_sample_value(m.FAILURES_METRIC,
                                    {"op": "put", "status": "403", "kind": "denied"}) == 1.0

    def test_label_normalization(self, clean_installs):
        reg = CollectorRegistry()
        m.install(reg)
        m.observe_failure("replicate", 403, "")
        assert reg.get_sample_value(m.FAILURES_METRIC,
                                    {"op": "other", "status": "403", "kind": "error"}) == 1.0
        m.observe_failure("put", 0, "upstream")
        assert reg.get_sample_value(m.FAILURES_METRIC,
                                    {"op": "put", "status": "0", "kind": "upstream"}) == 1.0

    def test_observe_duration_tolerates_bad_value(self, clean_installs):
        reg = CollectorRegistry()
        m.install(reg)
        m.observe_duration("put", None)      # → 0.0
        m.observe_duration("put", "bad")     # → 0.0
        assert reg.get_sample_value(f"{m.DURATION_METRIC}_count", {"op": "put"}) == 2.0


class TestMainRegistryExposure:
    def test_metrics_registered_in_insight_registry(self):
        """/metrics 出口（insight 域 registry）确实注册了本单两个指标名。"""
        from src.domains.insight.observability import registry as main_registry

        assert m.FAILURES_METRIC in main_registry._names_to_collectors
        assert m.DURATION_METRIC in main_registry._names_to_collectors

    def test_failure_visible_in_main_registry(self):
        """经存储层失败出口写入后，主 registry 能读到该序列（/metrics 可抓）。"""
        from src.domains.insight.observability import registry as main_registry
        from src.domains.runtime.storage import StorageError, storage_error_payload

        before = main_registry.get_sample_value(
            m.FAILURES_METRIC, {"op": "copy", "status": "0", "kind": "upstream"}) or 0.0
        m.observe_failure("copy", 0, "upstream")
        after = main_registry.get_sample_value(
            m.FAILURES_METRIC, {"op": "copy", "status": "0", "kind": "upstream"})
        assert after == before + 1.0
        # 同时确认 StorageError → 白名单 payload 链路可用于告警/响应
        err = StorageError("copy failed", op="copy", status=0, kind="upstream")
        assert storage_error_payload(err)["status"] == 0