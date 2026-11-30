"""Issue #4449：建箱失败/重试耗尽的 Prometheus 指标导出（架构守护 Informational 整改）。

背景：alerts.py 声明 seed 规则与 deploy/alerts.yml 一一对应，但两条新 seed 规则
（sandbox_setup_failed / sandbox_setup_retry_exhausted）此前在 yml 侧 0 命中，且
Prometheus 侧无对应导出指标。本套件看护三件事：
- kernel.sandbox_status_metrics 注册并导出两个 counter（reason/provider 维度）；
- sandbox_setup_retry.record_setup_failure 每次失败都会同步计数（DB 故障不丢指标）；
- deploy/alerts.yml 的 GrapeSandboxSetup* 规则与导出指标名一一对应。

不触真实沙箱/provider；指标走 prometheus_client 测试 registry。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel import sandbox_status_metrics as ssm
from src.domains.runtime.engine import sandbox_setup_retry as ssr

TID = "t_4449_metric_wire"


@pytest.fixture(autouse=True)
def _clean():
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM agent_tasks WHERE id=?", (TID,))
        except Exception:
            pass
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM agent_tasks WHERE id=?", (TID,))
        except Exception:
            pass
        db.commit()


def test_install_exports_setup_counters_by_reason_provider():
    from prometheus_client import CollectorRegistry

    reg = CollectorRegistry()
    assert ssm.install(reg) is True
    assert ssm.install(reg) is False  # 幂等
    labels = {"reason": "no_more_resource", "provider": "test-platform"}
    assert reg.get_sample_value(ssm.SETUP_FAILED_TOTAL_METRIC, labels) is None  # 初始未计数

    ssm.record_setup_failure(reason="no_more_resource", provider="test-platform")
    ssm.record_setup_failure(reason="no_more_resource", provider="test-platform")
    assert reg.get_sample_value(ssm.SETUP_FAILED_TOTAL_METRIC, labels) == 2
    # 未耗尽不计 exhausted
    assert reg.get_sample_value(ssm.SETUP_RETRY_EXHAUSTED_TOTAL_METRIC, labels) is None

    ssm.record_setup_failure(reason="no_more_resource", provider="test-platform", exhausted=True)
    assert reg.get_sample_value(ssm.SETUP_FAILED_TOTAL_METRIC, labels) == 3
    assert reg.get_sample_value(ssm.SETUP_RETRY_EXHAUSTED_TOTAL_METRIC, labels) == 1

    # 空 reason 归一为 other，不抛
    ssm.record_setup_failure(reason="", provider="")
    assert reg.get_sample_value(
        ssm.SETUP_FAILED_TOTAL_METRIC, {"reason": "other", "provider": ""}) == 1


def test_record_setup_failure_wires_prometheus_counter(monkeypatch):
    """接线守卫：record_setup_failure（stats 条目写库）必须同步 Prometheus 计数。"""
    calls = []

    def _spy(reason="", provider="", exhausted=False):
        calls.append((reason, provider, exhausted))

    monkeypatch.setattr(ssm, "record_setup_failure", _spy)
    out = ssr.record_setup_failure(
        TID, reason="quota_exceeded", provider="test-platform", exhausted=True)
    assert out["failed_count"] == 1 and out["exhausted_count"] == 1
    assert calls == [("quota_exceeded", "test-platform", True)]


def test_record_setup_failure_metrics_survive_db_error(monkeypatch):
    """DB 写失败（表不可用）时指标不丢：先计后写。"""
    from prometheus_client import CollectorRegistry

    reg = CollectorRegistry()
    ssm.install(reg)
    labels = {"reason": "no_more_resource", "provider": "test-platform"}

    class _BrokenLock:
        def __enter__(self):
            raise RuntimeError("db down")

        def __exit__(self, *a):
            return False

    monkeypatch.setattr("src.kernel.session_manager.db_lock", _BrokenLock())
    out = ssr.record_setup_failure(
        TID, reason="no_more_resource", provider="test-platform")
    assert out == {"failed_count": 0, "retry_count": 0, "exhausted_count": 0}
    assert reg.get_sample_value(ssm.SETUP_FAILED_TOTAL_METRIC, labels) == 1


def test_alerts_yml_rules_match_exported_metric_names():
    """deploy/alerts.yml 与 alerts.py seed_source 一一对应（alerts.py 顶部声明）。"""
    from src.domains.insight.observability import alerts as obs_alerts

    yml = open(os.path.join(os.path.dirname(__file__), "..", "..",
                            "deploy", "alerts.yml"), encoding="utf-8").read()
    for seed in ("GrapeSandboxSetupFailed", "GrapeSandboxSetupRetryExhausted"):
        rule = next((r for r in obs_alerts.SEED_RULES if r["seed_source"] == seed), None)
        assert rule is not None, f"seed rule missing: {seed}"
        assert f"- alert: {seed}" in yml, f"deploy/alerts.yml missing rule: {seed}"
    assert ssm.SETUP_FAILED_TOTAL_METRIC in yml
    assert ssm.SETUP_RETRY_EXHAUSTED_TOTAL_METRIC in yml
