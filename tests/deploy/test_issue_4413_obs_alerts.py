import os
import re
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
ALERTS = os.path.join(ROOT, "deploy", "alerts.yml")
RATE = "GrapeObsOpFailureRateHigh"
DENIED = "GrapeObsOpDeniedBurst"
DENIED_VOLUME = "GrapeObsOpDeniedVolumeHigh"

PROFILE_SPAN_MIN = 32
PROFILE_DENIED = 50
PROFILE_ATTACHMENT = 4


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


def _norm(expr: str) -> str:
    return " ".join(expr.split())


def _window_minutes(expr: str) -> int:
    match = re.search(r"\[(\d+)m\]", expr)
    assert match, f"no [Nm] window in: {expr}"
    return int(match.group(1))


def _gt_threshold(expr: str) -> float:
    values = re.findall(r">\s*([0-9]+(?:\.[0-9]+)?)", expr)
    assert values, f"no '> threshold' in: {expr}"
    return float(values[-1])


def _clamp_min_value(expr: str) -> float:
    match = re.search(r"clamp_min\([^,]+,\s*([0-9]+(?:\.[0-9]+)?)\)", expr)
    return float(match.group(1)) if match else 0.0


def _replay_ratio(expr: str, failures: int, requests: int) -> float:
    window = _window_minutes(expr)
    fail_inc = failures * window / PROFILE_SPAN_MIN
    req_inc = requests * window / PROFILE_SPAN_MIN
    return fail_inc / max(req_inc, _clamp_min_value(expr))


class TestFailureRateRule:
    def test_present_with_5m_window(self):
        rule = _rules()[RATE]
        assert rule["labels"]["severity"] == "warning"
        assert rule["for"] == "5m"

    def test_uses_count_increase_not_rate(self):
        expr = _norm(_rules()[RATE]["expr"])
        assert "increase(" in expr, expr
        assert "rate(" not in expr, expr

    def test_groups_by_op(self):
        expr = _norm(_rules()[RATE]["expr"])
        assert "sum by (op)" in expr, expr

    def test_numerator_filters_denied_and_upstream(self):
        expr = _norm(_rules()[RATE]["expr"])
        assert 'kind=~"denied|upstream"' in expr, expr
        assert "grape_obs_op_failures_total" in expr

    def test_denominator_is_duration_count(self):
        expr = _norm(_rules()[RATE]["expr"])
        assert "grape_obs_op_duration_seconds_count" in expr, expr
        assert "clamp_min(" in expr, "分母需 clamp_min 防 0 除"

    def test_threshold_is_five_percent(self):
        expr = _rules()[RATE]["expr"]
        assert "> 0.05" in expr


class TestFailureRateProfileReplay:

    def test_legacy_rate_minus_one_would_miss(self):
        per_sec = PROFILE_DENIED / (PROFILE_SPAN_MIN * 60)
        legacy_ratio = per_sec / max(per_sec, 1.0)
        assert legacy_ratio < 0.05, legacy_ratio

    def test_incident_profile_fires(self):
        expr = _rules()[RATE]["expr"]
        ratio = _replay_ratio(expr, PROFILE_DENIED, PROFILE_DENIED)
        assert ratio > _gt_threshold(expr), ratio

    def test_attachment_profile_also_fires(self):
        expr = _rules()[RATE]["expr"]
        ratio = _replay_ratio(expr, PROFILE_ATTACHMENT, PROFILE_ATTACHMENT)
        assert ratio > _gt_threshold(expr), ratio

    def test_group_by_op_not_diluted_by_healthy_reads(self):
        expr = _rules()[RATE]["expr"]
        global_ratio = PROFILE_DENIED / (PROFILE_DENIED + 5000)
        assert global_ratio < _gt_threshold(expr), global_ratio
        assert _replay_ratio(expr, PROFILE_DENIED, PROFILE_DENIED) > _gt_threshold(expr)

    def test_normal_profile_does_not_fire(self):
        expr = _rules()[RATE]["expr"]
        ratio = _replay_ratio(expr, failures=3, requests=10000)
        assert ratio < _gt_threshold(expr), ratio


class TestDeniedBurstRule:
    def test_present_with_critical_severity(self):
        rule = _rules()[DENIED]
        assert rule["labels"]["severity"] == "critical"
        assert rule["for"] == "5m"

    def test_only_counts_denied_and_groups_by_op_status(self):
        expr = _norm(_rules()[DENIED]["expr"])
        assert 'kind="denied"' in expr, expr
        assert "by (op, status)" in expr
        assert "increase(" in expr and "[5m]" in expr


class TestDeniedVolumeFallback:

    def test_present_with_critical_severity(self):
        rule = _rules()[DENIED_VOLUME]
        assert rule["labels"]["severity"] == "critical"
        assert rule["for"] == "5m"

    def test_uses_30m_absolute_increase(self):
        expr = _norm(_rules()[DENIED_VOLUME]["expr"])
        assert 'kind="denied"' in expr, expr
        assert "increase(" in expr and "[30m]" in expr
        assert "by (op, status)" in expr

    def test_burst_window_would_miss_profile(self):
        burst_inc = PROFILE_DENIED * 5 / PROFILE_SPAN_MIN
        assert burst_inc < 20, burst_inc

    def test_incident_profile_fires(self):
        expr = _rules()[DENIED_VOLUME]["expr"]
        window = _window_minutes(expr)
        denied_inc = PROFILE_DENIED * window / PROFILE_SPAN_MIN
        assert denied_inc > _gt_threshold(expr), denied_inc


class TestMetricNameParity:
    def test_metric_names_match_kernel_module(self):
        m = _obs_metrics()
        rules = _rules()
        assert m.FAILURES_METRIC in rules[RATE]["expr"]
        assert m.DURATION_METRIC in rules[RATE]["expr"]
        assert m.FAILURES_METRIC in rules[DENIED]["expr"]
        assert m.FAILURES_METRIC in rules[DENIED_VOLUME]["expr"]


class TestAnnotationRunbookFields:
    def test_annotation_matches_emitted_log_fields(self):
        for name in (RATE, DENIED, DENIED_VOLUME):
            ann = _rules()[name]["annotations"]
            text = ann["summary"] + " " + ann["description"]
            assert "obs_op_failed" in text, text
            for field in ("errorCode", "requestId", "x-obs-request-id"):
                assert field in text, f"{name} annotation missing {field}: {text}"
