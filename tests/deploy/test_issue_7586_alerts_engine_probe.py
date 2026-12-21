"""Issue #7586：deploy/alerts.yml 引擎探活终态/瞬时告警与指标契约同源。

钉住三件事（先例：tests/deploy/test_issue_3878_alerts_credential_rejected.py）：
- 指标名与 reason 标签取值 = insight observability 的 ENGINE_PROBE_REASONS；
- 终态告警（GrapeEngineCliMissingTerminal）只聚合 cli_missing，1h 窗口按 host 定位；
- 瞬时告警（GrapeEngineProbeTransient）显式排除 cli_missing，终态不计入抖动率。
"""
import os
import re
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

ALERTS = os.path.join(ROOT, "deploy", "alerts.yml")


def _rules():
    pytest.importorskip("yaml")
    import yaml
    with open(ALERTS, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return {r["alert"]: r for g in data["groups"] for r in g["rules"]}


def _metric_contract():
    from src.domains.insight.observability import (
        ENGINE_PROBE_FAILURES_METRIC, ENGINE_PROBE_REASONS)
    return ENGINE_PROBE_FAILURES_METRIC, set(ENGINE_PROBE_REASONS)


def test_terminal_alert_only_cli_missing():
    metric, _reasons = _metric_contract()
    rule = _rules()["GrapeEngineCliMissingTerminal"]
    assert f'{metric}{{reason="cli_missing"}}' in rule["expr"]
    assert "[1h]" in rule["expr"]
    assert "sum by (host)" in rule["expr"]


def test_transient_alert_excludes_cli_missing():
    metric, _reasons = _metric_contract()
    rule = _rules()["GrapeEngineProbeTransient"]
    assert f"{metric}" in rule["expr"]
    assert 'reason!="cli_missing"' in rule["expr"]
    assert 'reason="cli_missing"' not in rule["expr"]
    assert "[15m]" in rule["expr"]


def test_reason_labels_share_code_truth():
    _metric, reasons = _metric_contract()
    assert "cli_missing" in reasons
    # 终态与瞬时/环境桶互斥：cli_missing 不与容量/IO 桶混写
    assert reasons == {"cli_missing", "enospc", "edquot", "disk_io_error", "other"}
