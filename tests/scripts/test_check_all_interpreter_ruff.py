"""Issue #6495 / #6518：门禁解释器选择（scripts/grape-python.sh）+ F811 退出码分类。

解释器选择统一由 scripts/grape-python.sh 实现，行为在真实子进程里验证：
候选链固定为 GRAPE_PYTHON → /opt/grape/.venv → 仓库 .venv → ~/grape/.venv → python3。
用例把候选项换成受控假解释器并把真实解释器探测挡掉，覆盖：

1. 运行期依赖（fastapi 等）齐备的候选里优先带 ruff 者；无 ruff 时退回仅依赖齐备者；
2. 缺运行期依赖的候选即使带 ruff 也跳过；全部不可用时打印装包指引并 exit 1；
3. GRAPE_PYTHON 显式指定优先于候选链；
4. F811 退出码分类：0=PASS、2=醒目 SKIP 并继续（rc=0）、1=失败（rc=1）；
5. check-all.sh 消费 helper 选出的解释器并接上 F811 分类。
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent.parent
_HELPER = _REPO / "scripts" / "grape-python.sh"
_CHECK_ALL = _REPO / "scripts" / "check-all.sh"


def _make_fake_python(directory: Path, name: str, *, adequate: bool, ruff: bool) -> str:
    """假解释器：按参数回放运行期依赖探测与 `-m ruff --version` 的结果。"""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    body = f"""#!/bin/sh
if [ "$1" = "-c" ]; then exit {0 if adequate else 1}; fi
if [ "$1" = "-m" ] && [ "$2" = "ruff" ]; then exit {0 if ruff else 1}; fi
exit 1
"""
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def _sandbox(tmp_path: Path) -> Path:
    """复制 helper 到临时仓库树：候选链里的仓库/家目录 venv 由用例控制。"""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy2(_HELPER, repo / "scripts" / "grape-python.sh")
    return repo


def _run_helper(tmp_path: Path, repo: Path, *, home: Path, **env_extra):
    # PYTHONPATH 注入 import fastapi 即失败的毒模块：真实解释器（/opt/grape、python3）
    # 的探测随之失败，链上只剩用例放置的假解释器（shell 脚本不解析 import）。
    poison = tmp_path / "poison"
    poison.mkdir(exist_ok=True)
    (poison / "fastapi.py").write_text("raise ImportError('blocked')\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("GRAPE_PYTHON", "PYTHONPATH")}
    env["PATH"] = "/usr/bin:/bin"
    env["HOME"] = str(home)
    env["PYTHONPATH"] = str(poison)
    env.update(env_extra)
    return subprocess.run(["bash", str(repo / "scripts" / "grape-python.sh")],
                          capture_output=True, text=True, cwd=repo, env=env, timeout=60)


class TestHelperInterpreterSelection:
    def test_prefers_adequate_candidate_with_ruff(self, tmp_path):
        repo = _sandbox(tmp_path)
        home = tmp_path / "home"
        deploy = _make_fake_python(repo / ".venv" / "bin", "python", adequate=True, ruff=False)
        full = _make_fake_python(home / "grape" / ".venv" / "bin", "python",
                                 adequate=True, ruff=True)
        proc = _run_helper(tmp_path, repo, home=home)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == full
        assert proc.stdout.strip() != deploy

    def test_falls_back_to_adequate_candidate_without_ruff(self, tmp_path):
        repo = _sandbox(tmp_path)
        home = tmp_path / "home"
        deploy = _make_fake_python(repo / ".venv" / "bin", "python", adequate=True, ruff=False)
        proc = _run_helper(tmp_path, repo, home=home)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == deploy

    def test_skips_candidate_without_runtime_deps_even_if_ruff(self, tmp_path):
        repo = _sandbox(tmp_path)
        home = tmp_path / "home"
        broken = _make_fake_python(repo / ".venv" / "bin", "python",
                                   adequate=False, ruff=True)
        usable = _make_fake_python(home / "grape" / ".venv" / "bin", "python",
                                   adequate=True, ruff=False)
        proc = _run_helper(tmp_path, repo, home=home)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == usable
        assert proc.stdout.strip() != broken

    def test_no_usable_candidate_fails_loud_with_install_guide(self, tmp_path):
        repo = _sandbox(tmp_path)
        home = tmp_path / "home"
        _make_fake_python(repo / ".venv" / "bin", "python", adequate=False, ruff=False)
        proc = _run_helper(tmp_path, repo, home=home)
        assert proc.returncode == 1
        assert proc.stdout.strip() == ""
        assert "pip install" in proc.stderr
        assert "GRAPE_PYTHON=" in proc.stderr

    def test_explicit_grape_python_wins_over_ruff_capable_candidate(self, tmp_path):
        repo = _sandbox(tmp_path)
        home = tmp_path / "home"
        _make_fake_python(repo / ".venv" / "bin", "python", adequate=True, ruff=True)
        explicit = _make_fake_python(tmp_path / "explicit" / "bin", "python",
                                     adequate=True, ruff=False)
        proc = _run_helper(tmp_path, repo, home=home, GRAPE_PYTHON=explicit)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == explicit


def _extract_segment(begin: str, end: str) -> str:
    """从 check-all.sh 提取标记段（含标记行），交 bash eval 执行。"""
    text = _CHECK_ALL.read_text(encoding="utf-8")
    i = text.index(begin)
    j = text.index(end) + len(end)
    return text[i:j]


def _run_bash(script: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                          env={**os.environ, "SEG": _F811_SNIPPET}, timeout=60)


_F811_SNIPPET = _extract_segment("# >>> f811-classify:begin", "# <<< f811-classify:end")


class TestF811ExitCodeClassification:
    def test_zero_passes_silently(self):
        proc = _run_bash('eval "$SEG"; _gr_f811_classify 0')
        assert proc.returncode == 0
        assert proc.stdout.strip() == ""

    def test_exit_two_records_skip_and_continues(self):
        proc = _run_bash('eval "$SEG"; _gr_f811_classify 2')
        assert proc.returncode == 0
        assert "[SKIP]" in proc.stdout
        assert "环境缺失" in proc.stdout

    def test_exit_one_fails_closed(self):
        proc = _run_bash('eval "$SEG"; _gr_f811_classify 1 || exit 9')
        assert proc.returncode == 9

    def test_other_codes_fail_too(self):
        proc = _run_bash('eval "$SEG"; _gr_f811_classify 3 || exit 9')
        assert proc.returncode == 9


class TestCheckAllWiresHelperAndF811:
    def test_check_all_consumes_helper_and_classifies_f811_step(self):
        """主体装配：解释器取自 grape-python.sh，F811 步骤按退出码分类。"""
        text = _CHECK_ALL.read_text(encoding="utf-8")
        assert "grape-python.sh" in text
        assert '"$PY" scripts/check_f811.py' in text
        assert "_gr_f811_classify" in text
        # 内联探测（只按 fastapi 选、直接读 GRAPE_PYTHON）已移入 helper
        assert "_gr_pick" not in text
        assert '"${GRAPE_PYTHON:-}"' not in text