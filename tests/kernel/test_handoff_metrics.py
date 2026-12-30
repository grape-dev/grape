
from __future__ import annotations

import os

os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

from prometheus_client import CollectorRegistry

from src.kernel import handoff_metrics as hm


def test_observe_is_noop_before_install():
    saved = list(hm._INSTALLS)
    try:
        hm._INSTALLS.clear()
        assert hm.observe_check("missing") == "missing"
        assert hm.observe_alert("sent") == "sent"
    finally:
        hm._INSTALLS[:] = saved


def test_check_results_are_split_by_label():
    reg = CollectorRegistry()
    assert hm.install(reg) is True
    try:
        hm.observe_check("ok")
        hm.observe_check("missing")
        hm.observe_check("missing")
        hm.observe_check("unexpected-value")

        assert reg.get_sample_value(hm.CHECK_TOTAL_METRIC,
                                    {"result": "ok"}) == 1.0
        assert reg.get_sample_value(hm.CHECK_TOTAL_METRIC,
                                    {"result": "missing"}) == 2.0
        assert reg.get_sample_value(hm.CHECK_TOTAL_METRIC,
                                    {"result": "error"}) == 1.0
    finally:
        hm._INSTALLS[:] = [i for i in hm._INSTALLS if i["registry"] is not reg]


def test_alert_results_are_split_by_label():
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
    reg = CollectorRegistry()
    try:
        assert hm.install(reg) is True
        assert hm.install(reg) is False
    finally:
        hm._INSTALLS[:] = [i for i in hm._INSTALLS if i["registry"] is not reg]

def test_compensation_results_are_split_by_label():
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


def test_resume_results_are_split_by_label():
    reg = CollectorRegistry()
    assert hm.install(reg) is True
    try:
        hm.observe_resume("started")
        hm.observe_resume("started")
        hm.observe_resume("intermediate_limit")
        hm.observe_resume("session_busy")
        hm.observe_resume("handoff_ok")
        hm.observe_resume("requeue_failed")
        hm.observe_resume("status_not_active")
        hm.observe_resume("no_session")
        hm.observe_resume("engine_no_resume")
        hm.observe_resume("skipped")
        hm.observe_resume("unknown-value")

        assert reg.get_sample_value(hm.RESUME_TOTAL_METRIC,
                                    {"result": "started"}) == 2.0
        for result in ("intermediate_limit", "session_busy", "handoff_ok",
                       "requeue_failed", "status_not_active", "no_session",
                       "engine_no_resume"):
            assert reg.get_sample_value(hm.RESUME_TOTAL_METRIC,
                                        {"result": result}) == 1.0
        assert reg.get_sample_value(hm.RESUME_TOTAL_METRIC,
                                    {"result": "skipped"}) == 2.0
    finally:
        hm._INSTALLS[:] = [i for i in hm._INSTALLS if i["registry"] is not reg]


def test_observe_resume_is_noop_before_install():
    saved = list(hm._INSTALLS)
    try:
        hm._INSTALLS.clear()
        assert hm.observe_resume("started") == "started"
    finally:
        hm._INSTALLS[:] = saved
