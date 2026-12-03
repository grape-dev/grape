"""Issue #5370：codearts 安装器 wrapper KERNEL_DATA_DIR 启动期自愈（provisioning）。

缺陷：华为安装器生成的 wrapper（~/.codeartsdoer/installers/codearts）无条件
``export KERNEL_DATA_DIR="$HOME/.codeartsdoer/cli-data"``，覆盖平台为 per-task 数据目录
注入的值，使预写的写权限白名单（global.json write/edit=allow）从未生效。

修复：把该行改写为默认值语义 ``KERNEL_DATA_DIR="${KERNEL_DATA_DIR:-$HOME/.codeartsdoer/cli-data}"``，
并在安装期（install-worker.sh）、每次启动（start-worker.sh / systemd ExecStartPre）复用
**同一份实现**（scripts/codearts_cli_data_provision.sh）。

覆盖：幂等（一次改写 / 二次 no-op）、默认值语义两态（未注入 = 宿主机目录；已注入 =
注入值优先）、回滚开关 CODEARTS_PER_TASK_DATA=0、wrapper 缺失、单一实现守卫。
"""
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROVISION = ROOT / "scripts" / "codearts_cli_data_provision.sh"
INSTALL_SH = ROOT / "scripts" / "install-worker.sh"
START_SH = ROOT / "scripts" / "start-worker.sh"
UNIT = ROOT / "deploy" / "systemd" / "grape-worker-server.service"

FUNC = "provision_codearts_cli_data_default"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _run_provision(wrapper: Path, extra_env=None, home=None) -> subprocess.CompletedProcess:
    """在隔离环境里直接执行 provisioning 脚本（与 systemd ExecStartPre 同一入口）。"""
    env = dict(os.environ)
    for key in ("CODEARTS_WRAPPER", "CODEARTS_DEFAULT_CLI_DATA", "CODEARTS_PER_TASK_DATA"):
        env.pop(key, None)
    env["CODEARTS_WRAPPER"] = str(wrapper)
    if home:
        env["HOME"] = str(home)
    env.update(extra_env or {})
    return subprocess.run(["bash", str(PROVISION)], capture_output=True, text=True,
                          env=env, timeout=60)


def _write_wrapper(path: Path, line: str = 'export KERNEL_DATA_DIR="$HOME/.codeartsdoer/cli-data"',
                   indent: str = "", export: bool = True) -> None:
    body = "#!/usr/bin/env bash\n"
    body += "export PLUGIN_ENV=hc\n"
    body += f"{indent}{'export ' if export else ''}KERNEL_DATA_DIR=\"$HOME/.codeartsdoer/cli-data\""
    body += "  # real installer line shape\n"
    body += 'exec "$HOME/.codeartsdoer/installers/bin/codearts" "$@"\n'
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


class TestProvisioningIdempotent:
    def test_rewrites_unconditional_export_to_default_semantics(self, tmp_path):
        wrapper = tmp_path / "codearts"
        _write_wrapper(wrapper)
        r = _run_provision(wrapper)
        assert r.returncode == 0, r.stderr
        content = wrapper.read_text(encoding="utf-8")
        assert 'KERNEL_DATA_DIR="${KERNEL_DATA_DIR:-$HOME/.codeartsdoer/cli-data}"' in content
        assert 'KERNEL_DATA_DIR="$HOME/.codeartsdoer/cli-data"' not in content
        # 其余 export 与 exec 行保持原样（只改一行）
        assert "export PLUGIN_ENV=hc" in content
        assert 'exec "$HOME/.codeartsdoer/installers/bin/codearts" "$@"' in content
        # wrapper 可执行位不被重写破坏（installer 产物通常 0755）
        assert wrapper.stat().st_mode & 0o111
        # 首次改写留一份原始副本，便于回滚
        assert (tmp_path / "codearts.pre-5370.bak").is_file()

    def test_second_run_is_noop(self, tmp_path):
        wrapper = tmp_path / "codearts"
        _write_wrapper(wrapper)
        assert _run_provision(wrapper).returncode == 0
        first = wrapper.read_text(encoding="utf-8")
        mtime_first = wrapper.stat().st_mtime_ns
        r = _run_provision(wrapper)
        assert r.returncode == 0
        assert wrapper.read_text(encoding="utf-8") == first, "二次执行不得改写文件"
        assert wrapper.stat().st_mtime_ns == mtime_first, "二次执行不得触碰 mtime"
        assert "ok: wrapper already uses default-value semantics" in r.stdout

    def test_preserves_indent_and_missing_export_prefix(self, tmp_path):
        wrapper = tmp_path / "codearts"
        _write_wrapper(wrapper, export=False, indent="    ")
        assert _run_provision(wrapper).returncode == 0
        content = wrapper.read_text(encoding="utf-8")
        assert '    KERNEL_DATA_DIR="${KERNEL_DATA_DIR:-$HOME/.codeartsdoer/cli-data}"' in content
        assert "export KERNEL_DATA_DIR" not in content, "原行无 export，不得新加"

    def test_missing_wrapper_is_skipped_not_failed(self, tmp_path):
        r = _run_provision(tmp_path / "absent")
        assert r.returncode == 0, "节点未装 codearts 不得阻断安装/启动"
        assert "not found" in r.stdout

    def test_rollback_switch_skips_patch(self, tmp_path):
        wrapper = tmp_path / "codearts"
        _write_wrapper(wrapper)
        before = wrapper.read_text(encoding="utf-8")
        r = _run_provision(wrapper, {"CODEARTS_PER_TASK_DATA": "0"})
        assert r.returncode == 0
        assert wrapper.read_text(encoding="utf-8") == before, "回滚开关下不得改写 wrapper"
        assert "CODEARTS_PER_TASK_DATA" in r.stdout


class TestPreserveOriginalRhs:
    """PR #2879 QA CS5-16：改写默认值取原行 RHS，自定义默认目录不得被静默替换。"""

    def _write_custom(self, wrapper: Path, rhs: str, tail: str = ""):
        wrapper.write_text(
            "#!/usr/bin/env bash\n"
            f'export KERNEL_DATA_DIR="{rhs}"{tail}\n'
            'exec "$HOME/.codeartsdoer/installers/bin/codearts" "$@"\n',
            encoding="utf-8")
        wrapper.chmod(0o755)

    def test_custom_default_dir_preserved(self, tmp_path):
        wrapper = tmp_path / "codearts"
        self._write_custom(wrapper, "/data/custom/cli-data", "  # installer default")
        r = _run_provision(wrapper)
        assert r.returncode == 0, r.stderr
        content = wrapper.read_text(encoding="utf-8")
        assert 'KERNEL_DATA_DIR="${KERNEL_DATA_DIR:-/data/custom/cli-data}"' in content, \
            "改写默认值必须取原行 RHS（QA CS5-16）"
        assert "/data/custom/cli-data" in r.stdout, "非标准默认值须留可核对输出"
        # 行尾内联注释保留
        assert '# installer default' in content

    def test_empty_rhs_falls_back_with_warning(self, tmp_path):
        wrapper = tmp_path / "codearts"
        wrapper.write_text(
            "#!/usr/bin/env bash\nKERNEL_DATA_DIR=\n"
            'exec "$HOME/.codeartsdoer/installers/bin/codearts" "$@"\n',
            encoding="utf-8")
        wrapper.chmod(0o755)
        r = _run_provision(wrapper)
        assert r.returncode == 0, r.stderr
        assert "warning: non-standard KERNEL_DATA_DIR value" in r.stdout
        content = wrapper.read_text(encoding="utf-8")
        assert 'KERNEL_DATA_DIR="${KERNEL_DATA_DIR:-' in content


class TestMultiAssignmentSemantics:
    """PR #2879 QA CS3-08：任一无条件赋值行即不合规（sticky），逐行改写。"""

    def _write_multi(self, wrapper: Path):
        """前无条件 export、后 default 行——运行时注入值仍被前面覆盖的形态。"""
        wrapper.write_text(
            "#!/usr/bin/env bash\n"
            'export KERNEL_DATA_DIR="$HOME/.codeartsdoer/cli-data"\n'
            'KERNEL_DATA_DIR="${KERNEL_DATA_DIR:-$HOME/.codeartsdoer/cli-data}"\n'
            'exec "$HOME/.codeartsdoer/installers/bin/codearts" "$@"\n',
            encoding="utf-8")
        wrapper.chmod(0o755)

    def test_shell_judges_unconditional_and_rewrites(self, tmp_path):
        wrapper = tmp_path / "codearts"
        self._write_multi(wrapper)
        r = _run_provision(wrapper)
        assert r.returncode == 0, r.stderr
        content = wrapper.read_text(encoding="utf-8")
        assert 'KERNEL_DATA_DIR="${KERNEL_DATA_DIR:-$HOME/.codeartsdoer/cli-data}"' in content
        # 无条件行必须被逐行改写（保留其自身默认值），default 行原样保留且不重复
        assert content.count('KERNEL_DATA_DIR=') == 2
        assert 'KERNEL_DATA_DIR="$HOME/.codeartsdoer/cli-data"' not in content, \
            "无条件行残留即注入值仍被覆盖"

    def test_python_probe_judges_unconditional(self, tmp_path):
        from src.domains.runtime.engine.codearts import probe_wrapper_kernel_data_dir
        wrapper = tmp_path / "codearts"
        self._write_multi(wrapper)
        probe = probe_wrapper_kernel_data_dir(str(wrapper))
        assert probe["status"] == "unconditional", \
            "存在无条件赋值行即 overridden（QA CS3-08）"
        assert "KERNEL_DATA_DIR" in probe["line"]


class TestDefaultValueSemanticsTwoStates:
    """改写后的行在「未注入 / 已注入」两态下的取值（直接执行 wrapper 变量赋值语义）。"""

    def _eval_line(self, wrapper: Path, env) -> str:
        content = wrapper.read_text(encoding="utf-8")
        line = next(ln for ln in content.splitlines() if "KERNEL_DATA_DIR=" in ln)
        script = f'{line}\nprintf "%s" "$KERNEL_DATA_DIR"\n'
        full_env = {"HOME": str(Path.home()), "PATH": "/usr/bin:/bin"}
        full_env.update(env)
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                           env=full_env, timeout=30)
        assert r.returncode == 0, r.stderr
        return r.stdout

    def test_unset_keeps_host_cli_data(self, tmp_path):
        wrapper = tmp_path / "codearts"
        _write_wrapper(wrapper)
        assert _run_provision(wrapper).returncode == 0
        assert self._eval_line(wrapper, {}) == f"{Path.home()}/.codeartsdoer/cli-data"

    def test_injected_value_wins(self, tmp_path):
        wrapper = tmp_path / "codearts"
        _write_wrapper(wrapper)
        assert _run_provision(wrapper).returncode == 0
        injected = str(tmp_path / "codearts-tasks" / "t123" / "cli-data")
        assert self._eval_line(wrapper, {"KERNEL_DATA_DIR": injected}) == injected


class TestSingleImplementation:
    """单一实现守卫：安装期/启动期/systemd 复用同一函数，禁止各处各写一份。"""

    def test_function_defined_only_in_shared_script(self):
        assert f"{FUNC}() {{" in _read(PROVISION)
        assert f"{FUNC}() {{" not in _read(INSTALL_SH)
        assert f"{FUNC}() {{" not in _read(START_SH)

    def test_install_worker_sources_shared_script(self):
        content = _read(INSTALL_SH)
        assert "scripts/codearts_cli_data_provision.sh" in content
        assert f"provision_codearts_cli_data_default" in content

    def test_start_worker_sources_shared_script(self):
        content = _read(START_SH)
        assert "codearts_cli_data_provision.sh" in content
        assert f"{FUNC}" in content

    def test_systemd_exec_start_pre_runs_shared_script(self):
        content = _read(UNIT)
        assert "ExecStartPre=-/opt/grape/scripts/codearts_cli_data_provision.sh" in content

    def test_generated_start_script_calls_provisioning(self):
        """install-worker.sh 生成的 start-worker.sh（生产 nohup 路径）同样调用。"""
        content = _read(INSTALL_SH)
        assert f"{FUNC} ||" in content

    def test_grape_systemd_run_template_chain_calls_provisioning(self):
        """PR #2856 QA Required F1：生产模板链 grape@ → grape-systemd-run.sh → start-worker.py。"""
        content = _read(ROOT / "scripts" / "grape-systemd-run.sh")
        assert "codearts_cli_data_provision.sh" in content
        # 必须是真实调用（`<FUNC> ||`），不能只靠注释里出现函数名蒙混过关。
        call = f"{FUNC} ||"
        assert call in content
        # 必须在 exec start-worker.py 之前执行（否则重装后仍不自愈）
        assert content.index(call) < content.index(
            'exec "$PY" "$REPO_ROOT/scripts/start-worker.py"')

    def test_new_suites_registered_in_ci(self):
        """PR #2856 QA Required F2：三套新增回归必须挂进 CI（只本地跑 = 合入后回归不可见）。"""
        lint = _read(ROOT / ".github" / "workflows" / "lint.yml")
        for name in ("test_issue_5370_codearts_wrapper_provision.py",
                     "test_issue_5370_codearts_sweep.py",
                     "test_issue_5370_write_denied.py"):
            assert name in lint, f"{name} 未登记到 .github/workflows/lint.yml"


class TestNoChineseOutput:
    """脚本对用户/运维的输出（echo）保持英文（与 install-worker.sh 口径一致）。"""

    def test_echo_strings_are_english(self):
        import re
        cjk = re.compile(r"[\u4e00-\u9fff]")
        offenders = []
        for line in _read(PROVISION).splitlines():
            if line.lstrip().startswith("#"):
                continue
            for m in re.finditer(r'\b(?:echo|printf)\s+"([^"]*)"', line):
                if cjk.search(m.group(1)):
                    offenders.append(m.group(1))
        assert not offenders, offenders

class TestPythonProbe:
    """运行态探针与 shell 改写同口径：只认默认值语义为合规。"""

    def test_states(self, tmp_path):
        from src.domains.runtime.engine.codearts import probe_wrapper_kernel_data_dir
        assert probe_wrapper_kernel_data_dir(str(tmp_path / "absent"))["status"] == "missing"

        no_line = tmp_path / "no-line"
        no_line.write_text("#!/bin/sh\nexport PLUGIN_ENV=hc\n", encoding="utf-8")
        assert probe_wrapper_kernel_data_dir(str(no_line))["status"] == "no-line"

        uncond = tmp_path / "uncond"
        _write_wrapper(uncond)
        probe = probe_wrapper_kernel_data_dir(str(uncond))
        assert probe["status"] == "unconditional"
        assert "KERNEL_DATA_DIR" in probe["line"], "探针要带回命中的原始行便于排障"

        assert _run_provision(uncond).returncode == 0
        assert probe_wrapper_kernel_data_dir(str(uncond))["status"] == "default"

    def test_wrapper_path_env_override(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine import codearts as rc
        target = tmp_path / "custom-wrapper"
        monkeypatch.setenv("CODEARTS_WRAPPER", str(target))
        assert rc.wrapper_path() == str(target)

    def test_per_task_switch(self, monkeypatch):
        from src.domains.runtime.engine.codearts import codearts_per_task_data_enabled
        monkeypatch.delenv("CODEARTS_PER_TASK_DATA", raising=False)
        assert codearts_per_task_data_enabled() is True
        for off in ("0", "false", "OFF", "no"):
            monkeypatch.setenv("CODEARTS_PER_TASK_DATA", off)
            assert codearts_per_task_data_enabled() is False, off
        monkeypatch.setenv("CODEARTS_PER_TASK_DATA", "1")
        assert codearts_per_task_data_enabled() is True

    def test_overridden_reason_and_noop(self, tmp_path):
        from src.domains.runtime.engine import codearts as rc
        uncond = tmp_path / "uncond"
        _write_wrapper(uncond)
        probe = rc.probe_wrapper_kernel_data_dir(str(uncond))
        assert rc.note_wrapper_overridden(probe) == "codearts_data_dir_overridden"
        assert rc.note_wrapper_overridden({"status": "default"}) == ""
