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
    assert ssm.install(reg) is False
    labels = {"reason": "no_more_resource", "provider": "test-platform"}
    assert reg.get_sample_value(ssm.SETUP_FAILED_TOTAL_METRIC, labels) is None

    ssm.record_setup_failure(reason="no_more_resource", provider="test-platform")
    ssm.record_setup_failure(reason="no_more_resource", provider="test-platform")
    assert reg.get_sample_value(ssm.SETUP_FAILED_TOTAL_METRIC, labels) == 2
    assert reg.get_sample_value(ssm.SETUP_RETRY_EXHAUSTED_TOTAL_METRIC, labels) is None

    ssm.record_setup_failure(reason="no_more_resource", provider="test-platform", exhausted=True)
    assert reg.get_sample_value(ssm.SETUP_FAILED_TOTAL_METRIC, labels) == 3
    assert reg.get_sample_value(ssm.SETUP_RETRY_EXHAUSTED_TOTAL_METRIC, labels) == 1

    ssm.record_setup_failure(reason="", provider="")
    assert reg.get_sample_value(
        ssm.SETUP_FAILED_TOTAL_METRIC, {"reason": "other", "provider": ""}) == 1


def test_record_setup_failure_wires_prometheus_counter(monkeypatch):
    calls = []

    def _spy(reason="", provider="", exhausted=False):
        calls.append((reason, provider, exhausted))

    monkeypatch.setattr(ssm, "record_setup_failure", _spy)
    out = ssr.record_setup_failure(
        TID, reason="quota_exceeded", provider="test-platform", exhausted=True)
    assert out["failed_count"] == 1 and out["exhausted_count"] == 1
    assert calls == [("quota_exceeded", "test-platform", True)]


def test_record_setup_failure_metrics_survive_db_error(monkeypatch):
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
    from src.domains.insight.observability import alerts as obs_alerts

    yml = open(os.path.join(os.path.dirname(__file__), "..", "..",
                            "deploy", "alerts.yml"), encoding="utf-8").read()
    for seed in ("GrapeSandboxSetupFailed", "GrapeSandboxSetupRetryExhausted"):
        rule = next((r for r in obs_alerts.SEED_RULES if r["seed_source"] == seed), None)
        assert rule is not None, f"seed rule missing: {seed}"
        assert f"- alert: {seed}" in yml, f"deploy/alerts.yml missing rule: {seed}"
    assert ssm.SETUP_FAILED_TOTAL_METRIC in yml
    assert ssm.SETUP_RETRY_EXHAUSTED_TOTAL_METRIC in yml
