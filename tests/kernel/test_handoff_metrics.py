"""交接校验指标（A13）：install 前 no-op + 按结果分标签。"""

from __future__ import annotations

import os

os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

from prometheus_client import CollectorRegistry

from src.kernel import handoff_metrics as hm


def test_observe_is_noop_before_install():
    """未安装收集器时必须能安全调用（worker 包不带 prometheus_client 也 import）。"""
    saved = list(hm._INSTALLS)
    try:
        hm._INSTALLS.clear()
        assert hm.observe_check("missing") == "missing"
        assert hm.observe_alert("sent") == "sent"
    finally:
        hm._INSTALLS[:] = saved


def test_check_results_are_split_by_label():
    """自报完成的判定结果按枚举分流计数（ok / missing / error 各一条）。"""
    reg = CollectorRegistry()
    assert hm.install(reg) is True
    try:
        hm.observe_check("ok")
        hm.observe_check("missing")
        hm.observe_check("missing")
        hm.observe_check("unexpected-value")  # 未登记值归到 error，不涨基数

        assert reg.get_sample_value(hm.CHECK_TOTAL_METRIC,
                                    {"result": "ok"}) == 1.0
        assert reg.get_sample_value(hm.CHECK_TOTAL_METRIC,
                                    {"result": "missing"}) == 2.0
        assert reg.get_sample_value(hm.CHECK_TOTAL_METRIC,
                                    {"result": "error"}) == 1.0
    finally:
        hm._INSTALLS[:] = [i for i in hm._INSTALLS if i["registry"] is not reg]


def test_alert_results_are_split_by_label():
    """告警投递结果分 sent/deferred/no_channel/failed 四态。"""
    reg = CollectorRegistry()
    assert hm.install(reg) is True
    try:
        for result in ("sent", "deferred", "no_channel", "failed"):
            hm.observe_alert(result)
        for result in ("sent", "deferred", "no_channel", "failed"):
            assert reg.get_sample_value(hm.ALERT_TOTAL_METRIC,
                                        {"result": result}) == 1.0
    finally:
        hm._INSTALLS[:] = [i for i in hm._INSTALLS if i["registry"] is not reg]


def test_install_is_idempotent_per_registry():
    """同一 registry 二次 install 返回 False，不重复建收集器。"""
    reg = CollectorRegistry()
    try:
        assert hm.install(reg) is True
        assert hm.install(reg) is False
    finally:
        hm._INSTALLS[:] = [i for i in hm._INSTALLS if i["registry"] is not reg]

def test_compensation_results_are_split_by_label():
    """Issue #5484：完成时点缺交接的处置结果按枚举分流（驾驶舱分母/命中率）。"""
    reg = CollectorRegistry()
    assert hm.install(reg) is True
    try:
        hm.observe_compensation("compensated")
        hm.observe_compensation("idempotent")
        hm.observe_compensation("disabled")
        for result in ("compensated", "idempotent", "disabled"):
            assert reg.get_sample_value(hm.COMPENSATE_TOTAL_METRIC,
                                        {"result": result}) == 1.0
        assert reg.get_sample_value(hm.COMPENSATE_TOTAL_METRIC,
                                    {"result": "failed"}) is None
    finally:
        hm._INSTALLS[:] = [i for i in hm._INSTALLS if i["registry"] is not reg]
