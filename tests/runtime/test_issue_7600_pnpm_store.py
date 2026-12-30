"""Issue #7600：worker 会话 pnpm 默认 store 落在只读挂载，`pnpm -r` 默认必失败。

覆盖：
- 任务 env 装配阶段按 setdefault 补可写 ``PNPM_HOME`` / ``npm_config_store_dir`` /
  ``pnpm_config_store_dir``（目录已建）；
- 显式 ``env_extra`` 指定的 store/home 不被覆盖；
- 启动探活检出 store 不可写 → 装配阶段结构化告警 + 降级提示，fail-open 不抛错；
- ``pnpm store path`` 输出解析（多行取末个绝对路径、Windows 盘符、超时/相对行）锁定口径；
- 无 pnpm 且未注入 → 不适用，零副作用。
"""
import os
from types import SimpleNamespace

from src.domains.runtime.agents import executor as ex
from src.domains.runtime.engine import workspace_cache_env as wce


def _proc(stdout):
    """``subprocess.run`` 的返回替身：解析只看 stdout。"""
    return SimpleNamespace(stdout=stdout)


class TestInjectPnpmStore:
    def test_fills_writable_store_and_home(self, tmp_path):
        env = {"TASK_TMPDIR": str(tmp_path)}
        wce.inject_pnpm_store_env(env)
        for key in ("npm_config_store_dir", "pnpm_config_store_dir"):
            assert env[key] == str(tmp_path / "pnpm-store")
        assert env["PNPM_HOME"] == str(tmp_path / "pnpm-home")
        assert os.path.isdir(env["npm_config_store_dir"])
        assert os.path.isdir(env["PNPM_HOME"])

    def test_explicit_values_win(self, tmp_path):
        env = {"TASK_TMPDIR": str(tmp_path),
               "npm_config_store_dir": "/custom/store",
               "PNPM_HOME": "/custom/home"}
        wce.inject_pnpm_store_env(env)
        assert env["npm_config_store_dir"] == "/custom/store"
        assert env["PNPM_HOME"] == "/custom/home"
        # 两套前缀指向同一显式路径，否则不同 pnpm 版本会读到不同 store
        assert env["pnpm_config_store_dir"] == "/custom/store"

    def test_native_prefix_also_gap_filled(self, tmp_path):
        env = {"TASK_TMPDIR": str(tmp_path), "pnpm_config_store_dir": "/custom/native"}
        wce.inject_pnpm_store_env(env)
        assert env["pnpm_config_store_dir"] == "/custom/native"
        assert env["npm_config_store_dir"] == "/custom/native"
        assert env["PNPM_HOME"] == str(tmp_path / "pnpm-home")

    def test_no_session_tmpdir_no_side_effect(self):
        env = {}
        wce.inject_pnpm_store_env(env)
        assert env == {}


class TestProbe:
    def test_not_applicable_without_pnpm_or_declared_store(self, monkeypatch):
        monkeypatch.setattr(wce.shutil, "which", lambda *a, **k: None)
        env = {}
        assert wce.probe_pnpm_store(env)["applicable"] is False
        assert env == {}

    def test_writable_store_clean(self, tmp_path):
        env = {"TASK_TMPDIR": str(tmp_path)}
        wce.inject_pnpm_store_env(env)
        out = wce.probe_pnpm_store(env)
        assert out["readonly"] is False
        assert env["GRAPE_PNPM_STORE_PATH"] == str(tmp_path / "pnpm-store")
        assert env.get("GRAPE_PNPM_STORE_READONLY") is None

    def test_readonly_store_marked(self, monkeypatch):
        monkeypatch.setattr(wce, "_probe_path_writable",
                            lambda p: (False, "Read-only file system"))
        env = {"npm_config_store_dir": "/root/.local/share/pnpm/store"}
        out = wce.probe_pnpm_store(env)
        assert out["readonly"] is True
        assert env["GRAPE_PNPM_STORE_READONLY"] == "true"
        assert "Read-only" in env["GRAPE_PNPM_STORE_READONLY_REASON"]


class TestCliParse:
    """``pnpm store path`` 输出的解析口径（PATH 上有 pnpm 时才走的分支）。"""

    def _patch_which(self, monkeypatch):
        monkeypatch.setattr(wce.shutil, "which", lambda *a, **k: "/usr/bin/pnpm")
        monkeypatch.setenv("GRAPE_PNPM_CLI_TIMEOUT_SECONDS", "5")

    def test_takes_last_absolute_path_from_multiline(self, monkeypatch):
        self._patch_which(monkeypatch)
        monkeypatch.setattr(wce.subprocess, "run", lambda *a, **k: _proc(
            "pnpm: node_modules/.pnpm mismatch\n"
            "/tmp/project/.pnpm-store/v3\n"
            "/custom/store/v11\n"))
        assert wce._pnpm_from_cli({"PATH": "/usr/bin"}) == "/custom/store/v11"

    def test_accepts_windows_drive_path(self, monkeypatch):
        self._patch_which(monkeypatch)
        monkeypatch.setattr(wce.subprocess, "run",
                            lambda *a, **k: _proc("logging line\r\nC:\\Users\\u\\store\\v3\r\n"))
        assert wce._pnpm_from_cli({"PATH": "/usr/bin"}) == "C:\\Users\\u\\store\\v3"

    def test_relative_lines_ignored(self, monkeypatch):
        self._patch_which(monkeypatch)
        monkeypatch.setattr(wce.subprocess, "run", lambda *a, **k: _proc("v11\nstore/v3\n"))
        assert wce._pnpm_from_cli({"PATH": "/usr/bin"}) == ""

    def test_probe_failure_returns_empty(self, monkeypatch):
        self._patch_which(monkeypatch)

        def _boom(*a, **k):
            assert k.get("timeout") == 5.0
            raise wce.subprocess.TimeoutExpired(cmd=["pnpm"], timeout=5.0)

        monkeypatch.setattr(wce.subprocess, "run", _boom)
        assert wce._pnpm_from_cli({"PATH": "/usr/bin"}) == ""

    def test_unconfigured_timeout_skips_cli_probe(self, monkeypatch):
        self._patch_which(monkeypatch)
        monkeypatch.delenv("GRAPE_PNPM_CLI_TIMEOUT_SECONDS", raising=False)
        monkeypatch.setattr(
            wce.subprocess, "run",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("probe must not run without configured timeout")))
        assert wce._pnpm_from_cli({"PATH": "/usr/bin"}) == ""

        monkeypatch.setenv("GRAPE_PNPM_CLI_TIMEOUT_SECONDS", "0")
        assert wce._pnpm_from_cli({"PATH": "/usr/bin"}) == ""

    def test_no_pnpm_on_path_skips_cli(self, monkeypatch):
        monkeypatch.setattr(wce.shutil, "which", lambda *a, **k: None)
        assert wce._pnpm_from_cli({"PATH": "/usr/bin"}) == ""


class TestExecutorContract:
    def test_contract_injects_store(self, tmp_path):
        env = {"TASK_TMPDIR": str(tmp_path)}
        ex._apply_runtime_env_contract(env, event_type="a2a_event")
        assert env["npm_config_store_dir"] == str(tmp_path / "pnpm-store")
        assert env["pnpm_config_store_dir"] == str(tmp_path / "pnpm-store")
        assert env["PNPM_HOME"] == str(tmp_path / "pnpm-home")

    def test_contract_readonly_store_warns_fail_open(self, tmp_path, monkeypatch):
        monkeypatch.setattr(wce, "_probe_path_writable",
                            lambda p: (False, "Read-only file system"))
        captured = []

        def _warn(msg, *a, **k):
            captured.append(str(msg))

        monkeypatch.setattr(ex.log, "warning", _warn)
        env = {"TASK_TMPDIR": str(tmp_path), "npm_config_store_dir": "/ro/store"}
        ex._apply_runtime_env_contract(env, event_type="a2a_event", label="[Agent:coding] ")
        text = " ".join(captured)
        assert "pnpm store not writable" in text
        assert "--config.store-dir" in text
        assert env["npm_config_store_dir"] == "/ro/store"