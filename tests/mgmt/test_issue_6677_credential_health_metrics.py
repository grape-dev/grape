"""Issue #6677：推送凭据健康必须有可聚合/可告警的指标面（架构 F2）。

回归背景：凭据过期/撤权当时只有逐仓 UI 徽标与 INFO 日志，没有分母就没有比率、
没有告警——「凭据失效不可见」在指标面仍然不可见。本用例守住三件事：
指标模块存在且可注册、label 只有 provider+health（用户名/令牌不得进 label）、
观测调用点与告警规则确实接上了。
"""
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent


def test_metric_module_registers_and_counts():
    pytest.importorskip("prometheus_client")
    from prometheus_client import CollectorRegistry
    from src.kernel import credential_health_metrics as m

    m.reset_for_tests()
    reg = CollectorRegistry()
    assert m.install(reg) is True
    assert m.install(reg) is False  # 幂等

    m.record("gitcode", "expired")
    m.record("gitcode", "expired")
    m.record("github", "denied")
    m.record("gitcode", "ok")

    samples = {}
    for metric in reg.collect():
        if metric.name == "grape_credential_health":
            for s in metric.samples:
                if s.name.endswith("_total"):
                    samples[tuple(sorted(s.labels.items()))] = s.value
    assert samples[(("health", "expired"), ("provider", "gitcode"))] == 2.0
    assert samples[(("health", "denied"), ("provider", "github"))] == 1.0
    assert samples[(("health", "ok"), ("provider", "gitcode"))] == 1.0


def test_labels_are_bounded_enums_only():
    from src.kernel import credential_health_metrics as m

    # 未知 provider/health 一律归一；label 只有 (provider, health) 两维
    assert m._norm_provider("") == "other"
    assert m._norm_provider("x" * 40) == "other"
    assert m._norm_provider("非ascii") == "other"
    assert m._norm_health("bogus") == "other"
    import inspect
    src = inspect.getsource(m)
    assert '("provider", "health")' in src
    assert set(m.HEALTHS) >= {"ok", "expired", "denied"}


def test_wiring_and_alert_registered():
    ch = (ROOT / "src/domains/mgmt/user/credential_health.py").read_text(encoding="utf-8")
    assert "_record_health_metric" in ch
    assert "credential_health_metrics" in ch

    obs = (ROOT / "src/domains/insight/observability/__init__.py").read_text(encoding="utf-8")
    assert "_install_credential_health_metrics(registry)" in obs

    alerts = (ROOT / "deploy/alerts.yml").read_text(encoding="utf-8")
    assert "GrapeCredentialHealthDegraded" in alerts
    assert "grape_credential_health_total" in alerts
    # 阈值必须登记为待定（B2 口径）
    assert "<undecided" in alerts
