"""Issue #7147：worker 启动期 Go 工具链探测与 PATH 装配契约用例。

覆盖：
- 从 go.mod 解析 `go` 指令、从 `go version` 输出解析实际版本；
- 版本比较（含 patch 与 major.minor 等价格式）；
- 任务工作区下发现 go.mod，并在不阻断契约下输出期望/实际/处置建议；
- 真实 start-worker.sh 启动路径上 /usr/local/go/bin 优先于系统旧 go；
- install-worker 生成的 systemd unit / start-worker 脚本、静态 unit 与 systemd 启动脚本覆盖探测与 PATH。
"""
import importlib.util as _ilu
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
_SCRIPT = os.path.join(_ROOT, "scripts", "go_toolchain_probe.py")
_INSTALLER = Path(_ROOT, "scripts", "install-worker.sh")
_STATIC_UNIT = Path(_ROOT, "deploy", "systemd", "grape-worker-server.service")
_SYSTEMD_RUN = Path(_ROOT, "scripts", "grape-systemd-run.sh")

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


def _installer_block(marker):
    text = _INSTALLER.read_text(encoding="utf-8")
    start = text.index(marker)
    match = re.search(r"(?m)^EOF$", text[start:])
    assert match, f"install-worker.sh 缺少 heredoc 终止行: {marker}"
    return text[start:start + match.end()]


def _render_installer_block(marker, variables, extra=""):
    assignments = "".join(f"{key}={shlex.quote(str(value))}\n" for key, value in variables.items())
    script = "#!/usr/bin/env bash\nset -e\n" + assignments + _installer_block(marker) + "\n" + extra
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr
    return result


def _make_venv_python(venv: Path) -> None:
    bindir = venv / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    wrapper = bindir / "python"
    wrapper.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' "$@"\n', encoding="utf-8")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IEXEC)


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
        repo = workspace.joinpath("gitcode", "org", "svc", "issues", "7147", "pr-4022", "coding")
        repo.mkdir(parents=True)
        (repo / "go.mod").write_text("module svc\n\ngo 1.21\n", encoding="utf-8")
        go_bin = _write_fake_go(tmp_path / "bin", "go version go1.17.3 linux/arm64")
        out = _run(tmp_path, None, go_bin, target_dir=workspace)
        assert out.returncode == 0, out.stderr
        assert "期望" in out.stdout and "1.21" in out.stdout
        assert "1.17.3" in out.stdout

    def test_go_version_executed_once_for_multiple_go_modules(self, tmp_path):
        workspace = tmp_path / "workspace"
        for name in ("repo-a", "repo-b"):
            target = workspace / name
            target.mkdir(parents=True)
            (target / "go.mod").write_text("module demo\n\ngo 1.21\n", encoding="utf-8")
        counter = tmp_path / "go-calls.txt"
        bindir = tmp_path / "bin"
        bindir.mkdir()
        fake = bindir / "go"
        fake.write_text(
            "#!/bin/sh\n"
            f"echo x >> {shlex.quote(str(counter))}\n"
            "echo 'go version go1.17.3 linux/arm64'\n",
            encoding="utf-8",
        )
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        out = subprocess.run(
            [sys.executable, _SCRIPT, "--dir", str(workspace), "--go-bin", str(fake), "--json"],
            capture_output=True, text=True, timeout=30, check=False,
        )
        assert out.returncode == 0, out.stderr
        reports = json.loads(out.stdout)
        assert len(reports) == 2
        assert all(r["required"] == "1.21" and r["actual"] == "1.17.3" and r["ok"] is False for r in reports)
        assert counter.read_text(encoding="utf-8").splitlines() == ["x"]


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
    def test_installer_generated_unit_prioritizes_go_and_runs_probe(self, tmp_path):
        install_dir = tmp_path / "inst"
        (install_dir / "etc").mkdir(parents=True)
        service_file = install_dir / "grape.service"
        venv = install_dir / ".venv"
        _render_installer_block('cat > "$SERVICE_FILE" <<EOF', {
            "SERVICE_FILE": service_file,
            "INSTALL_DIR": install_dir,
            "DEVICE": "testdev",
            "VENV": venv,
            "WORKER_MODULE": "src.domains.runtime.engine.agent",
            "_START_LIMIT_BURST": "0",
            "_RESTART_POLICY": "always",
            "_UNIT_FACT_ENV": "",
            "ENV_FILE": install_dir / "etc" / "runtime.env",
        })
        content = service_file.read_text(encoding="utf-8")
        path_line = next(line for line in content.splitlines() if line.startswith("Environment=PATH="))
        tokens = path_line.split("=", 2)[2].split(":")
        assert tokens.index("/usr/local/go/bin") < tokens.index("/usr/bin")
        assert tokens[0].startswith(str(venv))
        pre_lines = [line for line in content.splitlines() if line.startswith("ExecStartPre=")]
        probe_lines = [line for line in pre_lines if "go_toolchain_probe.py" in line]
        assert probe_lines and "[go-probe]" in probe_lines[0]
        assert "$${DEVOPS_WORKSPACE_DIR:-/root/grape-workspaces}" in probe_lines[0]

    def test_installer_generated_start_script_runs_probe_before_agent(self, tmp_path):
        install_dir = tmp_path / "inst"
        (install_dir / "data").mkdir(parents=True)
        (install_dir / "etc").mkdir()
        venv = install_dir / ".venv"
        _make_venv_python(venv)
        _write_fake_go(venv / "bin", "go version go1.26.11 linux/arm64")
        (install_dir / "scripts").mkdir()
        shutil.copy2(_SCRIPT, install_dir / "scripts" / "go_toolchain_probe.py")
        module_dir = install_dir / "src" / "domains" / "runtime" / "engine"
        module_dir.mkdir(parents=True)
        for pkg in (
            install_dir / "src" / "__init__.py",
            install_dir / "src" / "domains" / "__init__.py",
            install_dir / "src" / "domains" / "runtime" / "__init__.py",
            module_dir / "__init__.py",
        ):
            pkg.write_text("", encoding="utf-8")
        (module_dir / "agent.py").write_text(
            "import shutil\n"
            "print('AGENT_GO=' + str(shutil.which('go')))\n",
            encoding="utf-8",
        )
        workspace = tmp_path / "workspace"
        repo = workspace.joinpath("gitcode", "org", "svc", "issues", "7147", "pr-4022", "coding")
        repo.mkdir(parents=True)
        (repo / "go.mod").write_text("module svc\n\ngo 99.0\n", encoding="utf-8")
        start_script = install_dir / "start-worker.sh"
        _render_installer_block(
            'cat > "$START_SCRIPT" <<EOF',
            {
                "START_SCRIPT": start_script,
                "INSTALL_DIR": install_dir,
                "_FACT_EXPORT_LINE": "",
                "ENV_FILE": install_dir / "etc" / "runtime.env",
                "VENV": venv,
                "WORKER_MODULE": "src.domains.runtime.engine.agent",
            },
            extra='chmod +x "$START_SCRIPT"\n',
        )
        script_content = start_script.read_text(encoding="utf-8")
        path_line = next(line for line in script_content.splitlines() if line.startswith("export PATH="))
        assert path_line.index("/usr/local/go/bin") < path_line.index("$PATH")
        assert "go_toolchain_probe.py" in script_content
        syntax = subprocess.run(["bash", "-n", str(start_script)], capture_output=True, text=True, check=False)
        assert syntax.returncode == 0, syntax.stderr
        home = tmp_path / "home"
        home.mkdir()
        env = dict(os.environ)
        env.update({
            "HOME": str(home),
            "DEVOPS_WORKSPACE_DIR": str(workspace),
            "PATH": "/usr/bin:/bin",
        })
        env.pop("PYTHONPATH", None)
        env.pop("PYTHONHOME", None)
        out = subprocess.run(
            ["bash", str(start_script), "--no-daemon"],
            capture_output=True, text=True, timeout=60, env=env, check=False,
        )
        assert out.returncode == 0, out.stderr + out.stdout
        lines = out.stdout.splitlines()
        probe_line = next(i for i, line in enumerate(lines) if "[start-worker]" in line and "Go 工具链版本低于" in line)
        agent_line = next(i for i, line in enumerate(lines) if line.startswith("AGENT_GO="))
        assert probe_line < agent_line
        resolved = Path(lines[agent_line].split("=", 1)[1]).resolve()
        assert resolved == Path(venv, "bin", "go").resolve()

    def test_worker_package_ships_probe_script(self):
        from src.kernel.worker_package import MANIFEST

        assert "scripts/go_toolchain_probe.py" in MANIFEST


class TestProductionStartupPaths:
    def test_static_unit_prioritizes_go_and_runs_probe(self):
        content = _STATIC_UNIT.read_text(encoding="utf-8")
        lines = content.splitlines()
        user = next(line.split("=", 1)[1] for line in lines if line.startswith("User="))
        home = f"/home/{user}"
        path_line = next(line for line in lines if line.startswith("Environment=PATH="))
        tokens = path_line.split("=", 2)[2].split(":")
        assert tokens.index("/usr/local/go/bin") < tokens.index("/usr/bin")
        assert tokens.index(f"{home}/.local/bin") < tokens.index("/usr/local/go/bin")
        pre_lines = [line for line in lines if line.startswith("ExecStartPre=")]
        probe_lines = [line for line in pre_lines if "go_toolchain_probe.py" in line]
        assert probe_lines and "[go-probe]" in probe_lines[0]
        assert f"${{DEVOPS_WORKSPACE_DIR:-{home}/grape-workspaces}}" in probe_lines[0]

    def test_systemd_run_worker_runs_probe_before_start_worker(self, tmp_path):
        repo = tmp_path / "repo"
        (repo / "scripts").mkdir(parents=True)
        shutil.copy2(_SYSTEMD_RUN, repo / "scripts" / "grape-systemd-run.sh")
        shutil.copy2(_SCRIPT, repo / "scripts" / "go_toolchain_probe.py")
        _make_venv_python(repo / "venv")
        (repo / "scripts" / "start-worker.py").write_text(
            "import shutil\n"
            "print('START_WORKER_GO=' + str(shutil.which('go')))\n",
            encoding="utf-8",
        )
        home = tmp_path / "home"
        fake_go = _write_fake_go(home / ".local" / "bin", "go version go1.26.11 linux/arm64")
        workspace = tmp_path / "workspace"
        nested = workspace.joinpath("gitcode", "org", "svc", "issues", "7147", "pr-4022", "coding")
        nested.mkdir(parents=True)
        (nested / "go.mod").write_text("module svc\n\ngo 99.0\n", encoding="utf-8")
        env = dict(os.environ)
        env.update({
            "HOME": str(home),
            "DEVOPS_WORKSPACE_DIR": str(workspace),
            "GRAPE_DOMAIN_DB_PASSWORD": "test-password",
            "PATH": "/usr/bin:/bin",
        })
        env.pop("GRAPE_3DB_ENV", None)
        env.pop("GRAPE_DSN_RUNTIME", None)
        out = subprocess.run(
            ["bash", str(repo / "scripts" / "grape-systemd-run.sh"), "worker"],
            capture_output=True, text=True, timeout=60, env=env, check=False,
        )
        assert out.returncode == 0, out.stderr + out.stdout
        lines = out.stdout.splitlines()
        probe_line = next(i for i, line in enumerate(lines) if "[go-probe]" in line and "Go 工具链版本低于" in line)
        worker_line = next(i for i, line in enumerate(lines) if line.startswith("START_WORKER_GO="))
        assert probe_line < worker_line
        resolved = Path(lines[worker_line].split("=", 1)[1]).resolve()
        assert resolved == Path(fake_go).resolve()