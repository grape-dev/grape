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

    def test_overlay_src_home_uses_helper(self):
        path = os.path.join(ROOT, "src", "domains", "runtime", "agents", "hermes_acp.py")
        with open(path, "r", encoding="utf-8") as f:
            src = f.read()
        assert "src_home = _hermes_home()" in src