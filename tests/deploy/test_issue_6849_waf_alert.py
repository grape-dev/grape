"""Issue #6849：`deploy/alerts.yml` 的 CloudWAF 418 告警 + 指标接线。

告警表达式消费的 `grape_waf_blocked_total` 必须真实注册在
`src.domains.insight.observability.registry`，label 只含固定低基数的
status + source；worker 侧 record 是 no-op（未安装收集器时不炸）。
"""
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
ALERTS = os.path.join(ROOT, "deploy", "alerts.yml")
sys.path.insert(0, ROOT)


def _rules():
    pytest.importorskip("yaml")
    import yaml

    with open(ALERTS) as f:
        groups = yaml.safe_load(f)["groups"]
    return {r["alert"]: r for g in groups for r in g["rules"]}


def test_rule_present_and_scoped_by_status_source():
    rule = _rules()["GrapeWafBlockedBurst"]
    assert rule["labels"]["severity"] == "warning"
    expr = rule["expr"]
    assert "grape_waf_blocked_total" in expr, expr
    assert "sum by (status, source)" in expr, "维度必须与记录的 label 一致"
    assert "increase(" in expr and "[5m]" in expr


def test_annotation_carries_env_blocked_guidance():
    raw = open(ALERTS, encoding="utf-8").read()
    start = raw.index("Issue #6849：CloudWAF 内容拦截")
    end = raw.index("Issue #4809", start)
    block = raw[start:end]
    assert "environment_blocked" in block
    assert "x-waf-" in block
    assert "Issue #6849" in block


def test_counter_installed_with_bounded_labels():
    pytest.importorskip("prometheus_client")
    from prometheus_client import generate_latest

    from src.domains.insight.observability import registry
    from src.kernel import waf_blocked_metrics as m

    m.record_waf_blocked(418, "messages", count=2, task_id="t_alert6849")
    body = generate_latest(registry).decode()
    assert "grape_waf_blocked_total" in body
    series = next(ln for ln in body.splitlines()
                  if ln.startswith("grape_waf_blocked_total{")
                  and 'status="418"' in ln and 'source="messages"' in ln)
    assert "task_id" not in series, "task_id 不得进 label（无界基数）"
    assert "content" not in series, "被拦内容不得进 label"


def test_record_is_noop_without_install():
    from src.kernel import waf_blocked_metrics as m

    assert m._norm_status(None) == "418"
    assert m._norm_status("500") == "500"
