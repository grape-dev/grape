"""Issue #7691：Windows 任务临时目录按平台归一为原生可写路径并在装配期自检。"""
import json
import os
import sys
import types

import pytest

from src.domains.runtime.engine import session_tmpdir as st
from src.domains.runtime.engine import os_adapter


def _windows(monkeypatch, temp_root=r"C:\Users\agent\AppData\Local\Temp",
             win32_temp_path: str | None = ""):
    """构造 Windows 形态；``win32_temp_path=None`` 时保留真实 GetTempPathW 查询路径。"""
    monkeypatch.setattr(os_adapter, "_IS_WINDOWS", True)
    if win32_temp_path is not None:
        # 真机 Windows 上 GetTempPathW 返回 runner 自己的临时根，会盖掉下面注入的 TEMP。
        monkeypatch.setattr(os_adapter, "_win32_temp_path", lambda: win32_temp_path)
    monkeypatch.setenv("TEMP", temp_root)
    return temp_root


class TestWindowsPathNormalization:
    def test_msys_tmp_maps_to_native_temp_root(self, monkeypatch):
        root = _windows(monkeypatch)
        assert os_adapter.normalize_temp_path("/tmp/opencode/t_x") == (
            root + r"\opencode\t_x")
        assert os_adapter.temp_dir() == root

    def test_env_temp_root_chain_completes_suffix_and_msys(self, monkeypatch):
        # 声明值缺失时逐级回落：LOCALAPPDATA 补 Temp、MSYS 形态转原生盘符。
        _windows(monkeypatch)
        monkeypatch.delenv("TEMP", raising=False)
        monkeypatch.delenv("TMP", raising=False)
        monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\agent\AppData\Local")
        assert os_adapter.temp_dir() == r"C:\Users\agent\AppData\Local\Temp"
        monkeypatch.setenv("TEMP", "/c/Users/agent/Tmp")
        assert os_adapter.temp_dir() == r"C:\Users\agent\Tmp"

    def test_get_temp_path_w_failure_is_logged_and_falls_back(self, monkeypatch, caplog):
        # Win32 查询失败必须留痕并回落环境变量；此前 except Exception: pass 静默吞掉。
        root = _windows(monkeypatch, win32_temp_path=None)
        monkeypatch.setattr(os_adapter, "sys", types.SimpleNamespace(platform="win32"))
        monkeypatch.setitem(sys.modules, "ctypes", types.SimpleNamespace())
        assert os_adapter.temp_dir() == root
        assert any("GetTempPathW" in r.message for r in caplog.records)

    def test_drive_and_cygdrive_paths_map_to_native_drive(self, monkeypatch):
        _windows(monkeypatch)
        assert os_adapter.normalize_temp_path("/c/work/report") == r"C:\work\report"
        assert os_adapter.normalize_temp_path("/cygdrive/D/foo/bar") == r"D:\foo\bar"
        assert os_adapter.normalize_temp_path(r"C:/work/report") == r"C:\work\report"
        assert os_adapter.normalize_temp_path("/c") == "C:\\"

    def test_non_windows_keeps_path_unchanged(self, monkeypatch, tmp_path):
        monkeypatch.setattr(os_adapter, "_IS_WINDOWS", False)
        assert os_adapter.normalize_temp_path("/tmp/opencode/t_x") == "/tmp/opencode/t_x"
        assert os_adapter.normalize_temp_path(r"C:\work\report") == r"C:\work\report"
        assert os_adapter.normalize_temp_path(str(tmp_path)) == str(tmp_path)


class TestWindowsSessionTmpdirInjection:
    def test_inject_normalizes_and_writes_standard_temp_vars(self, monkeypatch):
        root = _windows(monkeypatch)
        monkeypatch.setattr(os_adapter, "dir_writable", lambda *a, **k: True)
        env = st.inject_session_tmpdir_env({}, "t_win_1", root="/tmp")
        expected = root + r"\opencode\t_win_1"
        assert env[st.ENV_TASK_TMPDIR] == expected
        assert env[st.ENV_SESSION_DIR] == expected
        for key in st.ENV_STANDARD_TMP_KEYS:
            assert env[key] == expected
        assert env[st.ENV_TASK_TMPDIR_MSYS] == "/c/Users/agent/AppData/Local/Temp/opencode/t_win_1"
        # 原始值由 os.path.join(root, "opencode", task_id) 生成，分隔符随宿主平台。
        assert env[st.ENV_ORIGINAL] == os.path.join("/tmp", "opencode", "t_win_1")

    def test_inject_normalizes_external_declared_posix_path(self, monkeypatch):
        root = _windows(monkeypatch)
        monkeypatch.setattr(os_adapter, "dir_writable", lambda *a, **k: True)
        env = st.inject_session_tmpdir_env(
            {st.ENV_TASK_TMPDIR: "/tmp/opencode/t_ext", st.ENV_SESSION_DIR: "/tmp/opencode/t_ext"},
            "t_ext")
        assert env[st.ENV_TASK_TMPDIR] == root + r"\opencode\t_ext"
        assert env[st.ENV_TASK_TMPDIR] == env[st.ENV_SESSION_DIR]
        assert env[st.ENV_ORIGINAL] == "/tmp/opencode/t_ext"

    def test_inject_self_check_failure_reports_platform_and_path(self, monkeypatch, caplog):
        root = _windows(monkeypatch)
        monkeypatch.setattr(os_adapter, "dir_writable", lambda *a, **k: False)
        with pytest.raises(st.SessionTmpdirFallbackError) as excinfo:
            st.inject_session_tmpdir_env({}, "t_win_fail", root="/tmp")
        expected = root + r"\opencode\t_win_fail"
        assert excinfo.value.platform == "windows"
        assert excinfo.value.resolved_path == expected
        detail = json.loads(str(excinfo.value))
        assert detail["platform"] == "windows"
        assert detail["resolved_path"] == expected
        assert "临时目录不可写" in str(excinfo.value)
        assert any("临时目录不可写" in r.message for r in caplog.records)


class TestWindowsEnsureAssemblyCheck:
    def test_ensure_normalizes_external_declared_path_and_writes_vars(self, monkeypatch):
        root = _windows(monkeypatch)
        monkeypatch.setattr(st, "_try_prepare", lambda *a, **k: True)
        monkeypatch.setattr(st, "_declared_persistent", lambda *a, **k: True)
        env = {st.ENV_TASK_TMPDIR: "/tmp/opencode/t_ens"}
        out = st.ensure_session_tmpdir(env, "t_ens")
        expected = root + r"\opencode\t_ens"
        assert out[st.ENV_TASK_TMPDIR] == expected
        assert out[st.ENV_ORIGINAL] == "/tmp/opencode/t_ens"
        for key in st.ENV_STANDARD_TMP_KEYS:
            assert out[key] == expected

    def test_ensure_unwritable_windows_dir_raises_explicit_error(self, monkeypatch, caplog):
        root = _windows(monkeypatch)
        monkeypatch.setattr(st, "_try_prepare", lambda *a, **k: False)
        env = {st.ENV_TASK_TMPDIR: "/tmp/opencode/t_bad"}
        with pytest.raises(st.SessionTmpdirFallbackError) as excinfo:
            st.ensure_session_tmpdir(env, "t_bad")
        expected = root + r"\opencode\t_bad"
        assert excinfo.value.reason == st.FAILURE_FALLBACK_FAILED
        assert excinfo.value.platform == "windows"
        assert excinfo.value.resolved_path == expected
        assert "临时目录不可写" in str(excinfo.value)
        assert any("临时目录不可写" in r.message for r in caplog.records)


class TestNonWindowsRegression:
    def test_linux_inject_has_no_msys_vars_and_keeps_posix_path(self, monkeypatch, tmp_path):
        monkeypatch.setattr(os_adapter, "_IS_WINDOWS", False)
        env = st.inject_session_tmpdir_env({}, "t_linux", root=str(tmp_path))
        assert env[st.ENV_TASK_TMPDIR] == str(tmp_path / "opencode" / "t_linux")
        assert st.ENV_TASK_TMPDIR_MSYS not in env
        assert st.ENV_SESSION_DIR_MSYS not in env