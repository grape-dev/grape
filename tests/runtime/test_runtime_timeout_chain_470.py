import os
import sys

import pytest

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

os.environ.setdefault("GITCODE_API_TOKEN", "test_token")

from src.domains.runtime.engine.agent import _backend_for_engine
import src.domains.runtime.agents.hermes_acp as ha
import src.domains.runtime.agents.hwcloud_acp as hca


class TestHermesGlobalTimeoutEnv:

    def test_env_dict_overrides_os_environ(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_TASK_TIMEOUT", "7200")
        assert ha._global_timeout_for(600, env={"RUNTIME_TASK_TIMEOUT": "1800"}) == 1800.0

    def test_env_dict_overrides_default(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_TASK_TIMEOUT", raising=False)
        assert ha._global_timeout_for(600, env={"RUNTIME_TASK_TIMEOUT": "5400"}) == 5400.0

    def test_no_env_falls_back_to_os_environ(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_TASK_TIMEOUT", "7200")
        assert ha._global_timeout_for(600) == 7200.0

    def test_floor_protection_with_env(self):
        assert ha._global_timeout_for(600, env={"RUNTIME_TASK_TIMEOUT": "10"}) == 600.0

    def test_invalid_env_value_falls_back(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_TASK_TIMEOUT", raising=False)
        assert ha._global_timeout_for(600, env={"RUNTIME_TASK_TIMEOUT": "garbage"}) == 3600.0

    def test_none_env_keeps_legacy_behavior(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_TASK_TIMEOUT", raising=False)
        assert ha._global_timeout_for(600, env=None) == 3600.0


class TestHwcloudGlobalTimeoutEnv:

    def test_env_dict_overrides(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_TASK_TIMEOUT", "7200")
        assert hca._global_timeout_for(600, env={"RUNTIME_TASK_TIMEOUT": "1800"}) == 1800.0

    def test_invalid_env_falls_back(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_TASK_TIMEOUT", raising=False)
        assert hca._global_timeout_for(600, env={"RUNTIME_TASK_TIMEOUT": "x"}) == 3600.0


class TestWatchdogEnvPriority:

    def test_task_env_overrides_os_environ(self, monkeypatch):
        from src.domains.runtime.engine.agent import _watchdog_timeout_for
        monkeypatch.setenv("RUNTIME_TASK_TIMEOUT", "7200")
        assert _watchdog_timeout_for({"RUNTIME_TASK_TIMEOUT": "1800"}) == 1800.0

    def test_default_without_any_source(self, monkeypatch):
        from src.domains.runtime.engine.agent import _watchdog_timeout_for
        monkeypatch.delenv("RUNTIME_TASK_TIMEOUT", raising=False)
        assert _watchdog_timeout_for({}) == 3600.0

    def test_os_environ_when_task_env_missing(self, monkeypatch):
        from src.domains.runtime.engine.agent import _watchdog_timeout_for
        monkeypatch.setenv("RUNTIME_TASK_TIMEOUT", "900")
        assert _watchdog_timeout_for({}) == 900.0


class TestServerNoTaskTimeoutOverrideInjection:

    def test_returns_empty_kv(self, monkeypatch):
        from src.domains.runtime.engine.service import _runtime_timeout_env_kv
        monkeypatch.setenv("RUNTIME_TASK_TIMEOUT", "5400")
        assert _runtime_timeout_env_kv() == {}

    def test_empty_even_without_env(self, monkeypatch):
        from src.domains.runtime.engine.service import _runtime_timeout_env_kv
        monkeypatch.delenv("RUNTIME_TASK_TIMEOUT", raising=False)
        assert _runtime_timeout_env_kv() == {}
