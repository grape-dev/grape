import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

import pytest
from prometheus_client import CollectorRegistry

import src.kernel.obs_metrics as m


@pytest.fixture
def clean_installs(monkeypatch):
    monkeypatch.setattr(m, "_INSTALLS", [])
    return m


class TestInstall:
    def test_idempotent_per_registry(self, clean_installs):
        reg = CollectorRegistry()
        assert m.install(reg) is True
        assert m.install(reg) is False
        assert m.install(CollectorRegistry()) is True

    def test_observe_is_noop_without_install(self, clean_installs):
        m.observe_failure("put", 403, "denied")
        m.observe_duration("put", 0.1)


class TestSamples:
    def test_failure_counter_labels(self, clean_installs):
        reg = CollectorRegistry()
        m.install(reg)
        m.observe_failure("put", 403, "denied")
        m.observe_failure("put", 403, "denied")
        m.observe_failure("get", 500, "upstream")
        assert reg.get_sample_value(m.FAILURES_METRIC,
                                    {"op": "put", "status": "403", "kind": "denied"}) == 2.0
        assert reg.get_sample_value(m.FAILURES_METRIC,
                                    {"op": "get", "status": "500", "kind": "upstream"}) == 1.0

    def test_duration_count_is_request_total(self, clean_installs):
        reg = CollectorRegistry()
        m.install(reg)
        m.observe_duration("put", 0.2)
        m.observe_duration("put", 0.3)
        m.observe_failure("put", 403, "denied")
        m.observe_duration("put", 0.4)
        assert reg.get_sample_value(f"{m.DURATION_METRIC}_count", {"op": "put"}) == 3.0
        assert reg.get_sample_value(m.FAILURES_METRIC,
                                    {"op": "put", "status": "403", "kind": "denied"}) == 1.0

    def test_label_normalization(self, clean_installs):
        reg = CollectorRegistry()
        m.install(reg)
        m.observe_failure("replicate", 403, "")
        assert reg.get_sample_value(m.FAILURES_METRIC,
                                    {"op": "other", "status": "403", "kind": "error"}) == 1.0
        m.observe_failure("put", 0, "upstream")
        assert reg.get_sample_value(m.FAILURES_METRIC,
                                    {"op": "put", "status": "0", "kind": "upstream"}) == 1.0

    def test_observe_duration_tolerates_bad_value(self, clean_installs):
        reg = CollectorRegistry()
        m.install(reg)
        m.observe_duration("put", None)
        m.observe_duration("put", "bad")
        assert reg.get_sample_value(f"{m.DURATION_METRIC}_count", {"op": "put"}) == 2.0


class TestMainRegistryExposure:
    def test_metrics_registered_in_insight_registry(self):
        from src.domains.insight.observability import registry as main_registry

        assert m.FAILURES_METRIC in main_registry._names_to_collectors
        assert m.DURATION_METRIC in main_registry._names_to_collectors

    def test_failure_visible_in_main_registry(self):
        from src.domains.insight.observability import registry as main_registry
        from src.domains.runtime.storage import StorageError, storage_error_payload

        before = main_registry.get_sample_value(
            m.FAILURES_METRIC, {"op": "copy", "status": "0", "kind": "upstream"}) or 0.0
        m.observe_failure("copy", 0, "upstream")
        after = main_registry.get_sample_value(
            m.FAILURES_METRIC, {"op": "copy", "status": "0", "kind": "upstream"})
        assert after == before + 1.0
        err = StorageError("copy failed", op="copy", status=0, kind="upstream")
        assert storage_error_payload(err)["status"] == 0
