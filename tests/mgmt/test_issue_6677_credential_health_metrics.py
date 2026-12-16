"""Issue #6677：推送凭据健康必须有可聚合/可告警的指标面（架构 F2）。

回归背景：凭据过期/撤权当时只有逐仓 UI 徽标与 INFO 日志，没有分母就没有比率、
没有告警——「凭据失效不可见」在指标面仍然不可见。本用例守住四件事：
指标模块存在且可注册、label 只有 provider+health（用户名/令牌不得进 label）、
观测函数确实把回流结果递给计数器（行为断言，不是源码文本断言）、告警规则被解析出来。
"""
import pathlib

import pytest
import yaml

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
    assert set(m.HEALTHS) >= {"ok", "expired", "denied"}


def test_record_health_metric_forwards_and_never_raises(monkeypatch):
    """行为断言：回流函数的观测调用真的把 (provider, health) 递给了计数器。

    直接对 `credential_health_metrics.record` 打桩（函数内 import 取的是模块属性），
    不读源码文本——源码改名/重排不该让本用例红，接线断了才该红。
    """
    from src.kernel import credential_health_metrics as m
    from src.domains.mgmt.user import credential_health as ch

    calls = []
    monkeypatch.setattr(m, "record", lambda p, h: calls.append((p, h)))
    ch._record_health_metric("gitcode", "expired")
    assert calls == [("gitcode", "expired")]

    # 指标侧抛异常绝不能影响凭据回流主流程
    def _boom(*_a, **_k):
        raise RuntimeError("metrics down")

    monkeypatch.setattr(m, "record", _boom)
    ch._record_health_metric("gitcode", "expired")  # 不抛即通过


def test_alert_rule_parses_and_targets_metric():
    """告警装配用 yaml.safe_load 断言 alert 名与 expr，而不是文本 grep。"""
    data = yaml.safe_load((ROOT / "deploy/alerts.yml").read_text(encoding="utf-8"))
    rules = [r for g in data.get("groups", []) for r in g.get("rules", [])]
    rule = next((r for r in rules if r.get("alert") == "GrapeCredentialHealthDegraded"), None)
    assert rule is not None, "deploy/alerts.yml 缺 GrapeCredentialHealthDegraded"
    assert "grape_credential_health_total" in rule["expr"]
    assert "expired" in rule["expr"] and "denied" in rule["expr"]
    assert rule.get("for") == "5m"
    # 阈值必须登记为待定（B2 口径）：注释与规则在同一个块里
    text = (ROOT / "deploy/alerts.yml").read_text(encoding="utf-8")
    assert "<undecided" in text
    # 启动期确实注册了收集器
    obs = (ROOT / "src/domains/insight/observability/__init__.py").read_text(encoding="utf-8")
    assert "_install_credential_health_metrics(registry)" in obs


def test_domain_valid_is_folded_to_ok():
    """域侧 push_credential_health 用 "valid"；指标 must 收口到 ok（架构 C1）。"""
    from prometheus_client import CollectorRegistry
    from src.kernel import credential_health_metrics as m

    m.reset_for_tests()
    reg = CollectorRegistry()
    assert m.install(reg)
    m.record("gitcode", "valid")
    samples = {}
    for metric in reg.collect():
        if metric.name == "grape_credential_health":
            for s in metric.samples:
                if s.name.endswith("_total"):
                    samples.update(s.labels)
                    assert s.labels.get("health") != "other", f"valid 落到 other: {s.labels}"
    assert any(k == "health" for k in (samples or {}))
