"""Issue #6728：codearts wrapper 指向不存在的安装 target，探活恒 exit=127。

缺陷：宿主 PATH 上的 codearts wrapper（/usr/local/bin/codearts）第 2 行
``exec /home/<user>/.codeartsdoer/installers/codearts "$@"`` 指向不存在的文件，
探活恒 exit=127 + "No such file or directory"，被归为通用 backend degraded，
与「引擎未装」「CLI 缺失」不可区分。

修复（Spec，评论 209696280）：
- codearts.py：wrapper target 解析/存在性判定（ok / missing_target / no_target_line），
  CODEARTS_INSTALL_DIR 覆盖安装根；
- probe_dispatch.py：cli_run 127 + "No such file or directory" 仅对 canonical=codearts
  归类 ENGINE_WRAPPER_TARGET_MISSING（携带 wrapper/target 真实路径）；
- scripts/codearts_cli_data_provision.sh：target 自检（告警不阻断，回滚态同样告警）。

覆盖：target 缺失 / 正常 / 无 target 行三态、$HOME 展开、env 覆盖、
dispatch 归类与不误伤、脚本告警、安装链无 /home/<user> 硬编码。
"""
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROVISION = ROOT / "scripts" / "codearts_cli_data_provision.sh"
INSTALL_SH = ROOT / "scripts" / "install-worker.sh"
START_SH = ROOT / "scripts" / "start-worker.sh"
UNIT = ROOT / "deploy" / "systemd" / "grape-worker-server.service"

_NO_SUCH_FILE = (
    "/home/liufeitest/.codeartsdoer/installers/codearts: "
    "No such file or directory"
)


def _write_wrapper(path: Path, exec_line: str = None) -> Path:
    body = "#!/usr/bin/env bash\n"
    body += "export PLUGIN_ENV=hc\n"
    body += 'KERNEL_DATA_DIR="${KERNEL_DATA_DIR:-$HOME/.codeartsdoer/cli-data}"\n'
    body += (exec_line if exec_line is not None
             else 'exec "$HOME/.codeartsdoer/installers/bin/codearts" "$@"\n')
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _run_provision(wrapper: Path, home: Path, extra_env=None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    for key in ("CODEARTS_WRAPPER", "CODEARTS_DEFAULT_CLI_DATA",
                "CODEARTS_PER_TASK_DATA", "CODEARTS_INSTALL_DIR"):
        env.pop(key, None)
    env["CODEARTS_WRAPPER"] = str(wrapper)
    env["HOME"] = str(home)
    env.update(extra_env or {})
    return subprocess.run(["bash", str(PROVISION)], capture_output=True, text=True,
                          env=env, timeout=60)


class TestProbeWrapperTargetStates:
    """target 缺失 / 正常 / 无 target 行三态（probe_wrapper_target）。"""

    def test_missing_target(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        from src.domains.runtime.engine.codearts import probe_wrapper_target
        wrapper = _write_wrapper(tmp_path / "codearts",
                                 f'exec "{tmp_path / "absent" / "codearts"}" "$@"\n')
        probe = probe_wrapper_target(str(wrapper))
        assert probe["status"] == "missing_target"
        assert probe["path"] == str(wrapper)
        assert probe["target"] == str(tmp_path / "absent" / "codearts"), \
            "target 必须是展开后的真实路径（可核对）"

    def test_ok_target(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        from src.domains.runtime.engine.codearts import probe_wrapper_target
        real = tmp_path / "bin" / "codearts"
        real.parent.mkdir()
        real.write_text("#!/bin/sh\n", encoding="utf-8")
        real.chmod(0o755)
        wrapper = _write_wrapper(tmp_path / "codearts", f'exec "{real}" "$@"\n')
        probe = probe_wrapper_target(str(wrapper))
        assert probe["status"] == "ok"
        assert probe["target"] == str(real)

    def test_no_target_line(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        from src.domains.runtime.engine.codearts import probe_wrapper_target
        wrapper = _write_wrapper(tmp_path / "codearts", exec_line="")
        probe = probe_wrapper_target(str(wrapper))
        assert probe["status"] == "no_target_line"
        assert probe["target"] == ""

    def test_missing_wrapper(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        from src.domains.runtime.engine.codearts import probe_wrapper_target
        probe = probe_wrapper_target(str(tmp_path / "absent"))
        assert probe["status"] == "missing"

    def test_home_literal_expanded(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        from src.domains.runtime.engine.codearts import probe_wrapper_target
        wrapper = _write_wrapper(tmp_path / "codearts",
                                 'exec "$HOME/.codeartsdoer/installers/bin/codearts" "$@"\n')
        probe = probe_wrapper_target(str(wrapper))
        # $HOME 展开后仍指向 tmp_path 下的缺失文件 → missing_target + 真实路径
        assert probe["status"] == "missing_target"
        assert probe["target"] == str(
            tmp_path / ".codeartsdoer" / "installers" / "bin" / "codearts")

    def test_codearts_wrapper_env_override(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("CODEARTS_WRAPPER", str(tmp_path / "custom-wrapper"))
        from src.domains.runtime.engine.codearts import probe_wrapper_target, wrapper_path
        assert wrapper_path() == str(tmp_path / "custom-wrapper")
        assert probe_wrapper_target()["path"] == str(tmp_path / "custom-wrapper")

    def test_codearts_install_dir_override(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("CODEARTS_INSTALL_DIR", str(tmp_path / "custom-install"))
        from src.domains.runtime.engine.codearts import wrapper_path
        assert wrapper_path() == str(tmp_path / "custom-install" / "installers" / "codearts")
        monkeypatch.setenv("CODEARTS_WRAPPER", str(tmp_path / "explicit-wrapper"))
        assert wrapper_path() == str(tmp_path / "explicit-wrapper"), \
            "CODEARTS_WRAPPER 优先于 CODEARTS_INSTALL_DIR"


class TestProbeDispatchClassification:
    """cli_run 127 + No such file or directory：仅 codearts 归类，其余保原文案。"""

    def _fake_run(self, returncode, stderr):
        def _run(cmd, **kwargs):
            class _R:
                pass
            r = _R()
            r.returncode = returncode
            r.stdout = ""
            r.stderr = stderr
            return r
        return _run

    def test_codearts_127_classified_with_real_paths(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        from src.domains.runtime.engine import probe_dispatch
        wrapper = _write_wrapper(tmp_path / "codearts",
                                 f'exec "{tmp_path / "absent" / "codearts"}" "$@"\n')
        monkeypatch.setattr(probe_dispatch.subprocess, "run",
                            self._fake_run(127, f"bash: line 2: {_NO_SUCH_FILE}\n"))
        r = probe_dispatch.probe_deep("codearts", cli_path=str(wrapper))
        assert r["status"] == "fail"
        assert r["error"].startswith("ENGINE_WRAPPER_TARGET_MISSING")
        assert f"wrapper={wrapper}" in r["error"]
        assert f"target={tmp_path / 'absent' / 'codearts'}" in r["error"]

    def test_codearts_127_target_ok_keeps_original_text(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        from src.domains.runtime.engine import probe_dispatch
        real = tmp_path / "bin" / "codearts"
        real.parent.mkdir()
        real.write_text("#!/bin/sh\n", encoding="utf-8")
        real.chmod(0o755)
        wrapper = _write_wrapper(tmp_path / "codearts", f'exec "{real}" "$@"\n')
        monkeypatch.setattr(probe_dispatch.subprocess, "run",
                            self._fake_run(127, f"bash: {_NO_SUCH_FILE}\n"))
        r = probe_dispatch.probe_deep("codearts", cli_path=str(wrapper))
        assert r["error"].startswith("exit=127:"), "target 正常时不得归类"

    def test_codearts_127_without_no_such_file_keeps_original_text(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        from src.domains.runtime.engine import probe_dispatch
        wrapper = _write_wrapper(tmp_path / "codearts",
                                 f'exec "{tmp_path / "absent"}" "$@"\n')
        monkeypatch.setattr(probe_dispatch.subprocess, "run",
                            self._fake_run(127, "command not found\n"))
        r = probe_dispatch.probe_deep("codearts", cli_path=str(wrapper))
        assert r["error"].startswith("exit=127:")

    def test_other_engine_127_keeps_original_text(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        from src.domains.runtime.engine import probe_dispatch
        monkeypatch.setattr(probe_dispatch, "_opencode_model_probe_error", lambda: "")
        monkeypatch.setattr(probe_dispatch.subprocess, "run",
                            self._fake_run(127, f"bash: {_NO_SUCH_FILE}\n"))
        r = probe_dispatch.probe_deep("opencode")
        assert r["error"].startswith("exit=127:"), "其他引擎不得被 codearts 归类误伤"


class TestProvisionScriptTargetCheck:
    """provisioning 脚本 target 自检：告警不阻断（ExecStartPre=- 语义）。"""

    def test_missing_target_warns_without_blocking(self, tmp_path):
        wrapper = _write_wrapper(tmp_path / "codearts",
                                 f'exec "{tmp_path / "absent" / "codearts"}" "$@"\n')
        r = _run_provision(wrapper, tmp_path)
        assert r.returncode == 0, "第三方安装产物问题不得阻断启动"
        assert "ENGINE_WRAPPER_TARGET_MISSING" in r.stdout
        assert f"wrapper={wrapper}" in r.stdout
        assert f"target={tmp_path / 'absent' / 'codearts'}" in r.stdout

    def test_home_literal_target_warns_with_expanded_path(self, tmp_path):
        wrapper = _write_wrapper(tmp_path / "codearts",
                                 'exec "$HOME/.codeartsdoer/installers/bin/codearts" "$@"\n')
        r = _run_provision(wrapper, tmp_path)
        assert r.returncode == 0
        assert "ENGINE_WRAPPER_TARGET_MISSING" in r.stdout
        assert f"target={tmp_path}/.codeartsdoer/installers/bin/codearts" in r.stdout

    def test_warning_survives_rollback_switch(self, tmp_path):
        wrapper = _write_wrapper(tmp_path / "codearts",
                                 f'exec "{tmp_path / "absent" / "codearts"}" "$@"\n')
        before = wrapper.read_text(encoding="utf-8")
        r = _run_provision(wrapper, tmp_path, {"CODEARTS_PER_TASK_DATA": "0"})
        assert r.returncode == 0
        assert "ENGINE_WRAPPER_TARGET_MISSING" in r.stdout, \
            "回滚态同样要告警（安装完整性与 KERNEL_DATA_DIR 改写无关）"
        assert wrapper.read_text(encoding="utf-8") == before

    def test_ok_target_no_warning(self, tmp_path):
        real = tmp_path / "bin" / "codearts"
        real.parent.mkdir()
        real.write_text("#!/bin/sh\n", encoding="utf-8")
        real.chmod(0o755)
        wrapper = _write_wrapper(tmp_path / "codearts", f'exec "{real}" "$@"\n')
        r = _run_provision(wrapper, tmp_path)
        assert r.returncode == 0
        assert "ENGINE_WRAPPER_TARGET_MISSING" not in r.stdout

    def test_missing_wrapper_stays_skip(self, tmp_path):
        r = _run_provision(tmp_path / "absent", tmp_path)
        assert r.returncode == 0
        assert "not found" in r.stdout
        assert "ENGINE_WRAPPER_TARGET_MISSING" not in r.stdout

    def test_install_dir_env_changes_default_wrapper(self, tmp_path):
        """CODEARTS_INSTALL_DIR：安装根覆盖（与 Python wrapper_path 同口径）。"""
        env = dict(os.environ)
        for key in ("CODEARTS_WRAPPER", "CODEARTS_DEFAULT_CLI_DATA",
                    "CODEARTS_PER_TASK_DATA", "CODEARTS_INSTALL_DIR"):
            env.pop(key, None)
        env["CODEARTS_INSTALL_DIR"] = str(tmp_path / "custom-install")
        env["HOME"] = str(tmp_path)
        r = subprocess.run(
            ["bash", "-c", f'. "{PROVISION}"; _codearts_wrapper_path'],
            capture_output=True, text=True, env=env, timeout=60)
        assert r.stdout.strip() == str(tmp_path / "custom-install" / "installers" / "codearts")


class TestNoHardcodedUserHome:
    """codearts 安装/启动链不得出现 /home/<user> 一类硬编码（路径来自 $HOME 或显式 env）。"""

    def test_codearts_chain_has_no_home_literal(self):
        for path in (PROVISION, INSTALL_SH, START_SH, UNIT):
            content = path.read_text(encoding="utf-8")
            assert "/home/" not in content, \
                f"{path}: 出现 /home/ 字面量——路径应来自 $HOME 或 CODEARTS_* 显式配置"
