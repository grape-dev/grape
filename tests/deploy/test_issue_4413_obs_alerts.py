# -*- coding: utf-8 -*-
"""Issue #4413 S6：`deploy/alerts.yml` OBS 失败告警与指标口径一致性。

钉死四件事（口径漂移 = 告警静默）：
  1. 规则存在且 severity / for 与 Spec 一致（5 分钟窗口）；
  2. 失败率分子用 `kind=~"denied|upstream"`，分母用 duration 的 `_count`（与 #4413 实现同源）；
  3. 指标名与 `src/kernel/obs_metrics.py` 常量逐字一致（改名必须同步规则，否则永不触发）；
  4. annotation 的排障字段与 `obs_op_failed` 日志同口径（errorCode / requestId / x-obs-request-id）。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
ALERTS = os.path.join(ROOT, "deploy", "alerts.yml")
RATE = "GrapeObsOpFailureRateHigh"
DENIED = "GrapeObsOpDeniedBurst"


def _rules():
    pytest.importorskip("yaml")
    import yaml
    with open(ALERTS, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return {r["alert"]: r for g in data["groups"] for r in g["rules"]}


def _obs_metrics():
    pytest.importorskip("prometheus_client")
    import src.kernel.obs_metrics as m
    return m


class TestFailureRateRule:
    def test_present_with_5m_window(self):
        rule = _rules()[RATE]
        assert rule["labels"]["severity"] == "warning"
        assert rule["for"] == "5m"

    def test_numerator_filters_denied_and_upstream(self):
        expr = " ".join(_rules()[RATE]["expr"].split())
        assert 'kind=~"denied|upstream"' in expr, expr
        assert "grape_obs_op_failures_total" in expr

    def test_denominator_is_duration_count(self):
        """分母必须是 duration 直方图的 _count（每 op 都计时），否则失败率无基准。"""
        expr = " ".join(_rules()[RATE]["expr"].split())
        assert "grape_obs_op_duration_seconds_count" in expr, expr
        assert "clamp_min(" in expr, "分母需 clamp_min 防 0 除"

    def test_threshold_is_five_percent(self):
        expr = _rules()[RATE]["expr"]
        assert "> 0.05" in expr


class TestDeniedBurstRule:
    def test_present_with_critical_severity(self):
        rule = _rules()[DENIED]
        assert rule["labels"]["severity"] == "critical"
        assert rule["for"] == "5m"

    def test_only_counts_denied_and_groups_by_op_status(self):
        expr = " ".join(_rules()[DENIED]["expr"].split())
        assert 'kind="denied"' in expr, expr
        assert "by (op, status)" in expr
        assert "increase(" in expr and "[5m]" in expr


class TestMetricNameParity:
    def test_metric_names_match_kernel_module(self):
        m = _obs_metrics()
        rules = _rules()
        assert m.FAILURES_METRIC in rules[RATE]["expr"]
        assert m.DURATION_METRIC in rules[RATE]["expr"]
        assert m.FAILURES_METRIC in rules[DENIED]["expr"]


class TestAnnotationRunbookFields:
    def test_annotation_matches_emitted_log_fields(self):
        """告警指引 grep 的字段必须与 `obs_op_failed` 实际输出同口径。"""
        for name in (RATE, DENIED):
            ann = _rules()[name]["annotations"]
            text = ann["summary"] + " " + ann["description"]
            assert "obs_op_failed" in text, text
            for field in ("errorCode", "requestId", "x-obs-request-id"):
                assert field in text, f"{name} annotation missing {field}: {text}"