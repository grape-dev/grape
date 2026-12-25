import os
import sys

import pytest

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from src.kernel.config import _write_runtime_config_for_test, RUNTIME_CONFIG_PATH


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("RUNTIME_TASK_TIMEOUT", raising=False)
    monkeypatch.delenv("SWEEPER_LONG_RUNNING_MINUTES", raising=False)
    from src.domains.mgmt.user.db import set_meta_value
    set_meta_value("runtime_task_timeout", "")
    if os.path.exists(RUNTIME_CONFIG_PATH):
        os.remove(RUNTIME_CONFIG_PATH)
    yield
    if os.path.exists(RUNTIME_CONFIG_PATH):
        os.remove(RUNTIME_CONFIG_PATH)
    from src.kernel.config import invalidate_runtime_config_cache
    invalidate_runtime_config_cache()


class TestObservabilityStuck:

    def test_default_22(self):
        import src.domains.insight.observability as obs
        assert obs._stuck_minutes() == 22

    def test_scales_with_timeout(self):
        _write_runtime_config_for_test({"runtime_task_timeout": 7200})
        import src.domains.insight.observability as obs
        assert obs._stuck_minutes() == 44


class TestDashboardStuck:

    def test_default_22(self):
        from src.domains.insight.routes.dashboard import _stuck_minutes
        assert _stuck_minutes() == 22

    def test_scales_with_timeout(self):
        _write_runtime_config_for_test({"runtime_task_timeout": 7200})
        from src.domains.insight.routes.dashboard import _stuck_minutes
        assert _stuck_minutes() == 44


class TestCleanupOrphan:

    def test_default_360(self):
        from src.domains.runtime.engine.cleanup import _long_running_minutes
        assert _long_running_minutes() == 360

    def test_scales_with_timeout(self):
        _write_runtime_config_for_test({"runtime_task_timeout": 7200})
        from src.domains.runtime.engine.cleanup import _long_running_minutes
        assert _long_running_minutes() == 720

    def test_sweeper_env_still_overrides(self, monkeypatch):
        monkeypatch.setenv("SWEEPER_LONG_RUNNING_MINUTES", "120")
        from src.domains.runtime.engine.cleanup import _long_running_minutes
        assert _long_running_minutes() == 120
