import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

import pytest

from src.kernel.hermes_home import hermes_home


class TestHermesHomeDefault:
    def test_env_override_wins(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        assert hermes_home({"HERMES_HOME": "/custom/home", "LOCALAPPDATA": "C:/Local"}) == "/custom/home"

    def test_windows_defaults_to_localappdata(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        assert hermes_home({"LOCALAPPDATA": "C:/Users/u/AppData/Local"}) == os.path.join(
            "C:/Users/u/AppData/Local", "hermes"
        )

    def test_windows_without_localappdata_uses_appdata_local(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        got = hermes_home({})
        assert got.endswith(os.path.join("AppData", "Local", "hermes"))

    def test_posix_defaults_to_dot_hermes(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")
        assert hermes_home({}) == os.path.join(os.path.expanduser("~"), ".hermes")

    def test_data_dir_suffix(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        got = hermes_home({"LOCALAPPDATA": "C:/Local", "HERMES_DATA_DIR_SUFFIX": "-dev"})
        assert got == os.path.join("C:/Local", "hermes-dev")
        monkeypatch.setattr(sys, "platform", "linux")
        assert hermes_home({"HERMES_DATA_DIR_SUFFIX": "-dev"}).endswith(".hermes-dev")

    def test_overlay_src_home_uses_helper(self, tmp_path, monkeypatch):
        from src.domains.runtime.agents import hermes_acp as ha
        from src.kernel import hermes_home as hh
        import src.kernel.config as config

        home = tmp_path / "custom-hermes-home"
        home.mkdir()
        (home / "config.yaml").write_text("model: test\n", encoding="utf-8")
        monkeypatch.setattr(hh, "hermes_home", lambda *a, **k: str(home))
        monkeypatch.setattr(ha.shutil, "which", lambda binary: "/bin/true")
        monkeypatch.setattr(ha, "_overlay_supported", lambda: False)
        monkeypatch.setattr(config, "GRAPE_AGENT_SANDBOX", False)
        for key in ("RUNTIME_TASK_TIMEOUT", "HERMES_INIT_TIMEOUT",
                    "HERMES_INIT_RETRIES", "HERMES_SILENT_TIMEOUT"):
            monkeypatch.delenv(key, raising=False)

        class _NoopLock:
            def acquire(self, *a, **k):
                return True

            def release(self, *a, **k):
                return None

        monkeypatch.setattr(ha, "_SHARED_HOME_LOCK", _NoopLock())
        captured = {}

        class _Stop(Exception):
            pass

        def _fake_spawn(cmd, **kwargs):
            captured["env"] = kwargs.get("env")
            raise _Stop()

        monkeypatch.setattr(ha, "spawn_popen", _fake_spawn)

        with pytest.raises(_Stop):
            list(ha.HermesACPBackend().stream_execute(
                "prompt", str(tmp_path), max_exec_seconds=10))

        assert captured["env"]["HERMES_HOME"] == str(home)