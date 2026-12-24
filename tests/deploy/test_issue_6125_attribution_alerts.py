"""Issue #6125：`deploy/alerts.yml` 的两条归属告警（比率 + 单仓升级）。

同时钉死指标接线：告警表达式消费的 `grape_user_attribution_total` 必须真实注册在
`src.domains.insight.observability.registry`，label 只含固定枚举 outcome + provider + repo
（用户名永不进 label）。
"""
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
ALERTS = os.path.join(ROOT, "deploy", "alerts.yml")
sys.path.insert(0, ROOT)


def _alerts():
    pytest.importorskip("yaml")
    import yaml

    with open(ALERTS) as f:
        return yaml.safe_load(f)


def _rules():
    return {r["alert"]: r for g in _alerts()["groups"] for r in g["rules"]}


def test_miss_ratio_rule_present_and_provider_scoped():
    rule = _rules()["GrapeUserAttributionMissRatioHigh"]
    assert rule["labels"]["severity"] == "warning"
    assert rule["for"] == "15m"
    expr = rule["expr"]
    assert 'grape_user_attribution_total{outcome="miss"}' in expr, expr
    assert "sum by (provider)" in expr, "比率必须按 provider 聚合（repo/用户名不进 label）"
    assert "clamp_min" in expr, "分母需防除零"
    assert ">= 10" in expr, "低样本 provider 不应放大比率"


def test_miss_burst_rule_present_and_repo_scoped():
    rule = _rules()["GrapeUserAttributionMissBurst"]
    assert rule["labels"]["severity"] == "warning"
    assert rule["for"] == "5m"
    expr = rule["expr"]
    assert 'grape_user_attribution_total{outcome="miss"}' in expr, expr
    assert "sum by (repo)" in expr, "单仓升级必须按仓库聚合"
    assert "> 10" in expr, "阈值与 #3750 单仓升级同口径（10 次/分钟）"


def test_annotations_point_at_ledger_and_logs():
    raw = open(ALERTS, encoding="utf-8").read()
    start = raw.index("Issue #6125：归属解析 miss 比率")
    end = raw.index("Issue #4082", start)
    block = raw[start:end]
    assert "grape_t_user_attribution_pending" in block
    assert "not found in unified_user_mapping" in block
    assert "grape_user_attribution_total" in block


def test_counter_installed_with_bounded_labels():
    pytest.importorskip("prometheus_client")
    from prometheus_client import generate_latest

    from src.domains.insight.observability import registry
    from src.kernel import user_attribution_metrics as m

    m.record(m.OUTCOME_MISS, "gitcode", "gitcode:acme/alerts6125")
    body = generate_latest(registry).decode()
    assert "grape_user_attribution_total" in body
    series = next(ln for ln in body.splitlines()
                  if ln.startswith("grape_user_attribution_total{")
                  and 'outcome="miss"' in ln
                  and 'repo="gitcode:acme/alerts6125"' in ln)
    assert 'provider="gitcode"' in series
    assert "username" not in series
    assert m.OUTCOMES == ("identity_hit", "um_hit", "bot_hit", "miss",
                          "pending_claim", "other")
    # 枚举外一律折到 other（防 label 基数膨胀）
    assert m._norm_outcome("some-random-login") == m.OUTCOME_OTHER