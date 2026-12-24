"""Issue #7147：worker 启动期 Go 工具链探测与 PATH 装配契约用例。

覆盖：
- 从 go.mod 解析 `go` 指令、从 `go version` 输出解析实际版本；
- 版本比较（含 patch 与 major.minor 等价格式）；
- 任务工作区下发现 go.mod，并在不阻断契约下输出期望/实际/处置建议；
- 真实 start-worker.sh 启动路径上 /usr/local/go/bin 优先于系统旧 go；
- install-worker 生成的 systemd unit / start-worker 脚本与 worker 包清单覆盖该路径。
"""
import importlib.util as _ilu
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
_SCRIPT = os.path.join(_ROOT, "scripts", "go_toolchain_probe.py")

_spec = _ilu.spec_from_file_location("go_toolchain_probe", _SCRIPT)
probe = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(probe)


def _write_fake_go(directory, version_output):
    bindir = Path(directory)
    bindir.mkdir(parents=True, exist_ok=True)
    fake = bindir / "go"
    fake.write_text("#!/bin/sh\necho " + version_output + "\n", encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    return str(fake)


def _run(tmp_path, go_mod, go_bin, target_dir=None):
    if go_mod is not None and target_dir is None:
        (tmp_path / "go.mod").write_text(go_mod, encoding="utf-8")
    out = subprocess.run(
        [sys.executable, _SCRIPT, "--dir", str(target_dir or tmp_path), "--go-bin", go_bin],
        capture_output=True, text=True, timeout=30, check=False,
    )
    return out


class TestParsing:
    @pytest.mark.parametrize("text,expected", [
        ("module x\n\ngo 1.21\n", "1.21"),
        ("go 1.21.3\n", "1.21.3"),
        ("// go 1.18\n\ngo 1.22 // comment\n", "1.22"),
        ("module x\n", None),
        ("go\n", None),
    ])
    def test_parse_go_directive(self, text, expected):
        assert probe.parse_go_directive(text) == expected

    @pytest.mark.parametrize("text,expected", [
        ("go version go1.26.11 linux/arm64\n", "1.26.11"),
        ("go version go1.17.3 linux/amd64", "1.17.3"),
        ("command not found", None),
    ])
    def test_parse_go_version(self, text, expected):
        assert probe.parse_go_version(text) == expected

    @pytest.mark.parametrize("required,actual,expected", [
        ("1.21", "1.26.11", True),
        ("1.21", "1.21", True),
        ("1.21.3", "1.21.2", False),
        ("1.26", "1.17.3", False),
        ("1.21", "1.21.0", True),
    ])
    def test_version_at_least(self, required, actual, expected):
        assert probe.version_at_least(required, actual) is expected


class TestNonBlockingContract:
    def test_low_toolchain_warns_but_exits_zero(self, tmp_path):
        go_bin = _write_fake_go(tmp_path / "bin", "go version go1.17.3 linux/arm64")
        out = _run(tmp_path, "module demo\n\ngo 1.21\n", go_bin)
        assert out.returncode == 0, out.stderr
        for marker in ("期望", "实际", "处置建议"):
            assert marker in out.stdout
        assert "1.21" in out.stdout and "1.17.3" in out.stdout

    def test_satisfied_toolchain_has_no_warning(self, tmp_path):
        go_bin = _write_fake_go(tmp_path / "bin", "go version go1.26.11 linux/arm64")
        out = _run(tmp_path, "module demo\n\ngo 1.21\n", go_bin)
        assert out.returncode == 0
        assert "处置建议" not in out.stdout
        assert "1.26.11" in out.stdout

    def test_missing_go_mod_exits_zero(self, tmp_path):
        go_bin = _write_fake_go(tmp_path / "bin", "go version go1.26.11 linux/arm64")
        out = _run(tmp_path, None, go_bin)
        assert out.returncode == 0
        assert "1.26.11" in out.stdout

    def test_unusable_go_binary_exits_zero(self, tmp_path):
        out = _run(tmp_path, "module demo\n\ngo 1.21\n", str(tmp_path / "does-not-exist"))
        assert out.returncode == 0
        assert "无法执行 go" in out.stdout

    def test_workspace_root_discovers_nested_repo_go_mod(self, tmp_path):
        workspace = tmp_path / "workspace"
        repo = workspace / "gitcode" / "org" / "svc"
        repo.mkdir(parents=True)
        (repo / "go.mod").write_text("module svc\n\ngo 1.21\n", encoding="utf-8")
        go_bin = _write_fake_go(tmp_path / "bin", "go version go1.17.3 linux/arm64")
        out = _run(tmp_path, None, go_bin, target_dir=workspace)
        assert out.returncode == 0, out.stderr
        assert "期望" in out.stdout and "1.21" in out.stdout
        assert "1.17.3" in out.stdout


class TestWorkerStartupPath:
    def test_start_worker_prefers_go_toolchain_bin_over_system_go(self, tmp_path):
        worker = tmp_path / "worker"
        engine_dir = worker / "src" / "domains" / "runtime" / "engine"
        engine_dir.mkdir(parents=True)
        for pkg in (
            worker / "src" / "__init__.py",
            worker / "src" / "domains" / "__init__.py",
            worker / "src" / "domains" / "runtime" / "__init__.py",
            engine_dir / "__init__.py",
        ):
            pkg.write_text("", encoding="utf-8")
        (engine_dir / "agent.py").write_text(
            "import shutil\n"
            "print('RESOLVED_GO=' + str(shutil.which('go')))\n",
            encoding="utf-8",
        )
        new_go = _write_fake_go(tmp_path / "newgo" / "bin", "go version go1.26.11 linux/arm64")
        _write_fake_go(tmp_path / "sysgo" / "bin", "go version go1.17.3 linux/arm64")
        workspace = tmp_path / "workspace"
        repo = workspace / "gitcode" / "org" / "svc"
        repo.mkdir(parents=True)
        (repo / "go.mod").write_text("module svc\n\ngo 1.21\n", encoding="utf-8")
        home = tmp_path / "home"
        home.mkdir()
        cfg = tmp_path / "cfg"
        cfg.mkdir()
        env = dict(os.environ)
        env.update({
            "HOME": str(home),
            "GRAPE_WORKER_DIR": str(worker),
            "GRAPE_PYTHON": sys.executable,
            "GRAPE_WORKER_CONFIG_DIR": str(cfg),
            "GRAPE_GO_BIN_DIR": str(Path(new_go).parent),
            "DEVOPS_WORKSPACE_DIR": str(workspace),
            "PATH": str(tmp_path / "sysgo" / "bin") + os.pathsep + "/usr/bin:/bin",
        })
        env.pop("PYTHONPATH", None)
        env.pop("PYTHONHOME", None)
        out = subprocess.run(
            ["bash", os.path.join(_ROOT, "scripts", "start-worker.sh"), "--no-daemon"],
            capture_output=True, text=True, timeout=60, env=env, check=False,
        )
        assert out.returncode == 0, out.stderr + out.stdout
        resolved = [ln for ln in out.stdout.splitlines() if ln.startswith("RESOLVED_GO=")]
        assert resolved, out.stdout
        assert resolved[-1] == "RESOLVED_GO=" + str(Path(new_go).resolve()), out.stdout
        assert "[start-worker]" in out.stdout and "1.26.11" in out.stdout


class TestInstalledWorkerPaths:
    def test_install_worker_systemd_unit_and_generated_script_cover_toolchain(self):
        content = Path(_ROOT, "scripts", "install-worker.sh").read_text(encoding="utf-8")
        assert "Environment=PATH=$INSTALL_DIR/.venv/bin:$HOME/.local/bin:/usr/local/go/bin:" in content
        assert "/usr/local/go/bin:\\$PATH" in content
        assert content.count("scripts/go_toolchain_probe.py") >= 2

    def test_worker_package_ships_probe_script(self):
        from src.kernel.worker_package import MANIFEST

        assert "scripts/go_toolchain_probe.py" in MANIFEST