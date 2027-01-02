import ast
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src"
AGENT = REPO / "src/domains/runtime/engine/agent.py"
PS1_START = REPO / "scripts/start-worker.ps1"
PS1_INSTALL = REPO / "scripts/install-worker.ps1"
SH_INSTALL = REPO / "scripts/install-worker.sh"

# os.geteuid() 只在 POSIX 上存在：Windows 的 os 模块**没有**这个属性，裸调用即
# AttributeError。两种等效守卫：
#   1) 同一语句里先 hasattr(os, "geteuid") 判一下；
#   2) 调用被 try/except AttributeError 包住。
_GUARD_ATTR_ERROR = "AttributeError"


def _run_py(code: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO), capture_output=True, text=True, timeout=180,
        env={**os.environ, "GRAPE_ALLOW_ROOT_ENGINE": "1", "PYTHONPATH": str(REPO)},
    )


def test_self_check_works_when_geteuid_missing():
    code = (
        "import os, sys, runpy\n"
        "if hasattr(os, 'geteuid'): del os.geteuid\n"
        "assert not hasattr(os, 'geteuid')\n"
        "sys.argv = ['agent', '--self-check']\n"
        "runpy.run_module('src.domains.runtime.engine.agent', run_name='__main__')\n"
    )
    r = _run_py(code)
    assert r.returncode == 0, f"rc={r.returncode}\nstdout={r.stdout[-2000:]}\nstderr={r.stderr[-2000:]}"
    assert "self-check ok" in r.stdout, r.stdout[-800:]


def test_self_check_works_on_posix():
    r = _run_py(
        "import sys; sys.argv = ['agent', '--self-check']\n"
        "import runpy; runpy.run_module('src.domains.runtime.engine.agent', run_name='__main__')\n"
    )
    assert r.returncode == 0, f"rc={r.returncode}\nstdout={r.stdout[-1500:]}\nstderr={r.stderr[-1500:]}"
    assert "self-check ok" in r.stdout


def _euid_attr_nodes(tree) -> list:
    """所有 ``os.geteuid`` 属性访问节点（不含 ``getattr(os, "geteuid", ...)``）。"""
    out = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Attribute) and node.attr == "geteuid"
                and isinstance(node.value, ast.Name) and node.value.id == "os"):
            out.append(node)
    return out


def _covered_by_attribute_error_try(tree, lineno: int) -> bool:
    """该行是否落在某个 ``try: ... except AttributeError`` 的保护范围内。"""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try) or not node.body:
            continue
        start = node.body[0].lineno
        end = getattr(node.body[-1], "end_lineno", node.body[-1].lineno)
        if not (start <= lineno <= end):
            continue
        for handler in node.handlers:
            names = []
            if isinstance(handler.type, ast.Name):
                names = [handler.type.id]
            elif isinstance(handler.type, ast.Tuple):
                names = [e.id for e in handler.type.elts if isinstance(e, ast.Name)]
            if _GUARD_ATTR_ERROR in names:
                return True
    return False


def _has_same_line_hasattr(tree, lineno: int) -> bool:
    """同一行里是否有 ``hasattr(os, "geteuid")``。"""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if not (isinstance(fn, ast.Name) and fn.id == "hasattr"):
            continue
        if node.lineno != lineno:
            continue
        args = node.args
        if (len(args) >= 2 and isinstance(args[0], ast.Name) and args[0].id == "os"
                and isinstance(args[1], ast.Constant) and args[1].value == "geteuid"):
            return True
    return False


def _unguarded_euid_sites(root: Path, *, base: Path | None = None) -> tuple[list[str], int]:
    """返回 (未加守卫的调用点, 扫描到的 os.geteuid 总数)。"""
    base = base or REPO
    offenders: list[str] = []
    seen = 0
    for path in sorted(root.rglob("*.py")):
        try:
            label = path.relative_to(base).as_posix()
        except ValueError:
            label = path.as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError as exc:  # 语法错的模块交给别的门禁，这里不重复报
            offenders.append(f"{label}: 无法解析（{exc.msg}）")
            continue
        for node in _euid_attr_nodes(tree):
            seen += 1
            if _has_same_line_hasattr(tree, node.lineno):
                continue
            if _covered_by_attribute_error_try(tree, node.lineno):
                continue
            offenders.append(f"{label}:{node.lineno}: os.geteuid() 未加平台守卫")
    return offenders, seen


def test_no_unguarded_euid_in_src():
    """整棵 ``src/`` 都不许出现未加守卫的 ``os.geteuid()``。

    这条用例原本只扫 ``agent.py``，于是 ``os_adapter.py:309`` 的裸 ``os.geteuid()``
    一直漏网——它正是 ``windows-smoke`` 上 ``tests/runtime/test_os_adapter.py`` 那一簇
    红的根因，最后靠一条业务用例（`test_unix_returns_local_bin_candidate`）才暴露出来。
    门禁只覆盖一个文件，等于把「Windows 可移植性」这件事交给运气。

    用 AST 而不是逐行字符串匹配，是因为守卫有两种形态（同行 ``hasattr``、``try/except
    AttributeError``），纯文本匹配要么漏判 ``try`` 里的合法调用（``_is_root_execution``
    就是这样写的），要么被注释里的 ``os.geteuid()`` 误报。
    """
    offenders, seen = _unguarded_euid_sites(SRC)
    assert seen > 0, (
        "在 src/ 里一个 os.geteuid 都没扫到——要么守卫写法变了，要么扫描路径失效，"
        "门禁会静默放行")
    assert not offenders, "未加平台守卫的 os.geteuid():\n" + "\n".join(offenders)


def test_euid_scanner_flags_bare_call_and_accepts_guards(tmp_path):
    """自检：扫描器既不能漏掉裸调用，也不能误报两种合法守卫。"""
    root = tmp_path / "src"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "bare.py").write_text(
        "import os\n"
        "def f():\n"
        "    return os.geteuid() == 0\n",
        encoding="utf-8",
    )
    (root / "pkg" / "hasattr_guard.py").write_text(
        "import os\n"
        "def f():\n"
        "    return hasattr(os, 'geteuid') and os.geteuid() == 0\n",
        encoding="utf-8",
    )
    (root / "pkg" / "try_guard.py").write_text(
        "import os\n"
        "def f():\n"
        "    try:\n"
        "        return os.geteuid() == 0\n"
        "    except AttributeError:\n"
        "        return False\n",
        encoding="utf-8",
    )
    offenders, seen = _unguarded_euid_sites(root, base=tmp_path)
    assert seen == 3, f"应扫到 3 处 os.geteuid，实际 {seen}"
    assert len(offenders) == 1, f"应只报 1 处，实际:\n" + "\n".join(offenders)
    assert "bare.py:3" in offenders[0]


def test_windows_daemon_keeps_boot_log():
    s = PS1_START.read_text(encoding="utf-8")
    assert "worker-boot.log" in s, "start-worker.ps1 未把启动输出落盘"
    assert "2>&1" in s and "$env:ComSpec" in s, "start-worker.ps1 未用 cmd 重定向捕获 stderr"
    assert "Tail 20" in s, "启动失败时未打印日志尾部（现场仍拿不到崩溃原因）"


def test_windows_installer_prechecks_before_stopping_old_worker():
    s = PS1_INSTALL.read_text(encoding="utf-8")
    check_at = s.find("--self-check")
    stop_at = s.find("停掉旧 daemon")
    assert check_at != -1, "install-worker.ps1 缺启动预检（--self-check）"
    assert stop_at != -1, "install-worker.ps1 结构变了：找不到停旧 daemon 段"
    assert check_at < stop_at, "启动预检必须在停旧 worker 之前执行，否则失败即离线"


def test_posix_installer_prechecks_before_stopping_old_worker():
    s = SH_INSTALL.read_text(encoding="utf-8")
    check_at = s.find("_start_check")
    assert check_at != -1, "install-worker.sh 缺 _start_check 启动预检"
    assert s.count("--self-check") >= 1
    stop_at = s.find("stop_own_worker", s.find("# ===== 6."))
    assert stop_at != -1
    assert check_at < stop_at
