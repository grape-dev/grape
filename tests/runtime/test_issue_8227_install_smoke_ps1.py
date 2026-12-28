"""Issue #8227: Windows installer import smoke check must not pass a multi-line
PowerShell here-string through python's `-c` (PowerShell 5.1 strips inner double
quotes in native argument passing -> SyntaxError in the smoke script).

Contracts guarded here (behaviour-facing, not PowerShell implementation details):
- No here-string variable is handed to python via `-c`.
- install-worker.ps1 stages the smoke code in a temp file, runs it by script
  path with the venv interpreter, and removes the temp file in a `finally`.
- The smoke script itself behaves when executed by path: it succeeds against a
  complete package tree and fails with the missing-module list otherwise.
- The smoke module list stays in sync across install-worker.ps1,
  install-worker.sh and install-pull.sh.
- User-visible failure / success log wording remains intact.
"""

import os
import re
import subprocess
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
PS1 = os.path.join(ROOT, "scripts", "install-worker.ps1")
SH_WORKER = os.path.join(ROOT, "scripts", "install-worker.sh")
SH_PULL = os.path.join(ROOT, "scripts", "install-pull.sh")


def _read(path):
    with open(path, encoding="utf-8-sig") as f:
        return f.read()


def _here_string_assignments(content):
    """Map PowerShell here-string variable name -> block text."""
    return {m.group(1): m.group(2)
            for m in re.finditer(r"\$(\w+)\s*=\s*@'\r?\n(.*?)\r?\n'@",
                                 content, re.DOTALL)}


def _smoke_var_and_code(content):
    for name, block in _here_string_assignments(content).items():
        if "importlib" in block and "modules" in block:
            return name, block
    assert False, "install-worker.ps1 应保留冒烟代码 here-string（importlib + modules）"


def _modules_from_python(src):
    m = re.search(r"modules\s*=\s*\((.*?)\)", src, re.DOTALL)
    assert m, "smoke 代码应定义 modules 元组"
    return [line.split("#", 1)[0].strip().strip('\",').strip('"')
            for line in m.group(1).splitlines()
            if line.strip() and line.split("#", 1)[0].strip().startswith('"')]


def _modules_from_sh(content, marker="<<'PY'"):
    idx = content.find(marker)
    assert idx != -1, f"脚本应包含 {marker} heredoc 冒烟段"
    tail = content[idx + len(marker):]
    end = re.search(r"^\s*PY\s*$", tail, re.MULTILINE)
    assert end, "heredoc 应以 PY 结尾"
    return _modules_from_python(tail[:end.start()])


def _temp_file_vars(content):
    """Variables assigned from a fresh temp path (GetTempPath / New-TemporaryFile)."""
    names = []
    for m in re.finditer(r"\$(\w+)\s*=\s*[^\r\n]*", content):
        line = m.group(0)
        if "GetTempPath()" in line or "New-TemporaryFile" in line:
            names.append(m.group(1))
    return names


def _write_stub_packages(root, modules):
    for name in modules:
        parts = name.split(".")
        for depth in range(1, len(parts)):
            pkg_dir = os.path.join(root, *parts[:depth])
            os.makedirs(pkg_dir, exist_ok=True)
            open(os.path.join(pkg_dir, "__init__.py"), "a", encoding="utf-8").close()
        open(os.path.join(root, *parts) + ".py", "w", encoding="utf-8").close()


def _run_smoke_script(tmp_path, code, target_dir):
    script = tmp_path / "grape-import-smoke.py"
    script.write_text(code, encoding="utf-8")
    return subprocess.run([sys.executable, str(script), str(target_dir)],
                          capture_output=True, text=True, timeout=60)


class TestInstallWorkerPs1SmokeCheck:

    def test_no_here_string_passed_to_python_dash_c(self):
        content = _read(PS1)
        here_vars = set(_here_string_assignments(content))
        offending = []
        for i, line in enumerate(content.splitlines(), 1):
            for m in re.finditer(r"(?:\s|^)-c\s+\$(\w+)", line):
                if m.group(1) in here_vars:
                    offending.append((i, line.strip()[:120]))
        assert not offending, (
            "不得把多行 here-string 变量经 python -c 传入（PowerShell 5.1 剥内层双引号，"
            f"Issue #8227）: {offending}"
        )

    def test_smoke_code_staged_to_temp_file_and_run_by_path(self):
        content = _read(PS1)
        smoke_var, _ = _smoke_var_and_code(content)
        file_vars = _temp_file_vars(content)
        assert file_vars, "冒烟代码应写入系统临时文件"
        smoke_ref = "$" + smoke_var
        file_refs = ["$" + v for v in file_vars]
        write_lines = [ln for ln in content.splitlines()
                       if re.search(r"WriteAllText|Set-Content|Out-File", ln)]
        assert any(smoke_ref in ln and any(f in ln for f in file_refs)
                   for ln in write_lines), "应把冒烟代码写入临时 .py 文件"
        exec_ok = any(
            re.search(r"&\s*\$\w*(?:Venv|Python)\w*\s+\$(?:%s)\b" % "|".join(file_vars), ln)
            for ln in content.splitlines())
        assert exec_ok, "应改为按脚本路径执行冒烟文件（`& $VenvPy <smokeFile> <Dir>`）"

    def test_temp_smoke_file_cleaned_up_in_finally(self):
        content = _read(PS1)
        file_vars = _temp_file_vars(content)
        assert file_vars
        cleanup_ok = False
        for block in re.findall(r"finally\s*\{([^}]*)\}", content, re.DOTALL):
            if "Remove-Item" in block and any(("$" + v) in block for v in file_vars):
                cleanup_ok = True
                break
        assert cleanup_ok, "临时冒烟文件应在 finally 中清理"

    def test_failure_and_success_wording_preserved(self):
        content = _read(PS1)
        assert "New code import smoke check failed" in content
        assert "New worker package import smoke check failed" in content
        assert "New code import smoke check passed" in content

    def test_smoke_modules_consistent_across_installers(self):
        _, code = _smoke_var_and_code(_read(PS1))
        ps1_mods = _modules_from_python(code)
        sh_worker_mods = _modules_from_sh(_read(SH_WORKER))
        sh_pull_mods = _modules_from_sh(_read(SH_PULL))
        assert len(ps1_mods) >= 10, f"ps1 冒烟模块清单解析异常: {ps1_mods}"
        assert ps1_mods == sh_worker_mods, (
            f"install-worker.ps1 与 install-worker.sh 冒烟模块清单不一致: {ps1_mods} vs {sh_worker_mods}"
        )
        assert ps1_mods == sh_pull_mods, (
            f"install-worker.ps1 与 install-pull.sh 冒烟模块清单不一致: {ps1_mods} vs {sh_pull_mods}"
        )

    def test_smoke_script_behaves_when_run_by_path(self, tmp_path):
        _, code = _smoke_var_and_code(_read(PS1))
        compile(code, "<smokeCode>", "exec")
        modules = _modules_from_python(code)
        stub_dir = tmp_path / "stub"
        _write_stub_packages(str(stub_dir), modules)
        ok = _run_smoke_script(tmp_path, code, stub_dir)
        assert ok.returncode == 0, ok.stdout + ok.stderr
        missing_dir = tmp_path / "empty"
        missing_dir.mkdir()
        bad = _run_smoke_script(tmp_path, code, missing_dir)
        assert bad.returncode == 1
        out = bad.stdout + bad.stderr
        assert "src.kernel.config" in out, out