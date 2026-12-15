"""Issue #6865：锁内重活外移（R1/R2/R4）的防回归断言。

三步锁正确性整改的第二步：把「锁内做网络/打包重活」移出临界区。这里用可注入的
锁探针 + AST 结构断言把结论固化，避免下一个提交又把重活塞回锁里：

1. 守卫脚本把锁实体扩到 `_repo_lock` / `_build_lock` / `_A2A_DRAIN_LOCK` 后，
   合成违规必须被抓到（门禁非空转）；
2. worker_package：整包 gzip 写在 `_build_lock` 之外，原子替换/版本戳落盘仍在锁内；
3. repogit：三处远端 fetch（`ensure_repo_base` / `_refresh_local_mirror` /
   `ensure_delivery_commit`）都不在 `with _repo_lock(...)` 的语句跨度内。
"""
from __future__ import annotations

import ast
import contextlib
import importlib.util
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
REPOGIT = REPO / "src" / "domains" / "runtime" / "engine" / "repogit.py"
GATE_SCRIPT = REPO / "scripts" / "check_db_lock_external_io.py"


def _load_gate_module():
    spec = importlib.util.spec_from_file_location("check_db_lock_external_io_6865", GATE_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_gate_detects_repo_lock_call_form_violation():
    """带参上下文管理器 `with _repo_lock(base):` 内的 subprocess 必须被抓到。"""
    gate = _load_gate_module()
    source = (
        "def bad(base):\n"
        "    with _repo_lock(base):\n"
        "        subprocess.run(['git', 'fetch'])\n"
    )
    assert gate.scan_source("src/synthetic.py", source), \
        "守卫未识别 `with _repo_lock(x):` 带参形态（重活会重新泄回锁内）"


def test_gate_detects_build_and_drain_lock_violation():
    gate = _load_gate_module()
    build_src = (
        "def bad():\n"
        "    with _build_lock, _crossproc_lock():\n"
        "        subprocess.run(['pip', 'install'])\n"
    )
    drain_src = (
        "def bad():\n"
        "    if not _A2A_DRAIN_LOCK.acquire(blocking=False):\n"
        "        return\n"
        "    try:\n"
        "        client = _make_remote_client()\n"
        "        client.dispatch()\n"
        "    finally:\n"
        "        _A2A_DRAIN_LOCK.release()\n"
    )
    assert gate.scan_source("src/synthetic.py", build_src), "_build_lock 锁内 subprocess 未被抓到"
    assert gate.scan_source("src/synthetic.py", drain_src), "_A2A_DRAIN_LOCK 锁内远端投递未被抓到"


def test_gate_reports_no_violation_on_src_with_extended_locks():
    gate = _load_gate_module()
    violations = gate.scan_tree()
    detail = "\n".join(
        f"{v['file']}:{v['lineno']} {v['function']} -> {v['call']}" for v in violations)
    assert violations == [], f"扩展锁实体后 src 内仍有锁内外部 IO：\n{detail}"


class _ProbeLock:
    """记录当前是否被持有的上下文管理器锁（仅测试用）。"""

    def __init__(self):
        self.held = False

    def __enter__(self):
        self.held = True
        return self

    def __exit__(self, *exc):
        self.held = False

    def acquire(self, *a, **k):
        self.held = True
        return True

    def release(self):
        self.held = False


def test_worker_package_build_heavy_work_runs_outside_build_lock(tmp_path, monkeypatch):
    import src.kernel.worker_package as wp

    cache = tmp_path
    monkeypatch.setattr(wp, "CACHE_DIR", str(cache))
    monkeypatch.setattr(wp, "PKG_PATH", str(cache / "grape-worker.tar.gz"))
    monkeypatch.setattr(wp, "VERSION_PATH", str(cache / "VERSION"))
    monkeypatch.setattr(wp, "WHEELS_DIR", str(cache / "wheels"))
    (cache / "wheels").mkdir()
    monkeypatch.setattr(wp, "MANIFEST", ["pyproject.toml"])
    monkeypatch.setattr(wp, "_find_pythons", lambda: {})
    monkeypatch.setattr(wp, "_ensure_wheels", lambda py_version="": str(cache / "wheels"))
    monkeypatch.setattr(wp, "_ensure_grape_cli_wheel", lambda d: d)
    monkeypatch.setattr(wp, "package_version", lambda force=False: "probe-ver")
    monkeypatch.setattr(wp, "_compute_worker_code_version", lambda: "probe-ver")

    probe = _ProbeLock()
    monkeypatch.setattr(wp, "_build_lock", probe)

    @contextlib.contextmanager
    def _noop_crossproc():
        yield

    monkeypatch.setattr(wp, "_crossproc_lock", _noop_crossproc)

    seen = {}

    orig_open = wp.tarfile.open

    def _open(*a, **k):
        seen["tar_held"] = probe.held
        return orig_open(*a, **k)

    monkeypatch.setattr(wp.tarfile, "open", _open)

    orig_replace = wp.os.replace

    def _replace(*a, **k):
        seen["replace_held"] = probe.held
        return orig_replace(*a, **k)

    monkeypatch.setattr(wp.os, "replace", _replace)

    pkg = wp.build_package()
    assert Path(pkg).is_file()
    assert seen.get("tar_held") is False, "整包 gzip 写仍持有 _build_lock（重活未外移）"
    assert seen.get("replace_held") is True, "原子替换未在 _build_lock 内完成（提交阶段丢失互斥）"


def _repo_lock_spans(fn: ast.FunctionDef) -> list[tuple[int, int]]:
    spans = []
    for node in ast.walk(fn):
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                expr = item.context_expr
                func = expr.func if isinstance(expr, ast.Call) else expr
                name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
                if name == "_repo_lock":
                    spans.append((node.lineno, node.end_lineno or node.lineno))
    return spans


def _call_lines(fn: ast.FunctionDef, name: str) -> list[int]:
    lines = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            f = node.func
            callee = f.id if isinstance(f, ast.Name) else getattr(f, "attr", "")
            if callee == name:
                lines.append(node.lineno)
    return lines


def _find_fn(tree: ast.Module, name: str) -> ast.FunctionDef:
    return next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)


def test_repogit_fetch_calls_are_outside_repo_lock():
    """结构约定守卫（非缺陷判据）：远端 fetch 调用不得落在 `_repo_lock` 语句跨度内。

    这是对源码结构的**约定**检查，不是行为断言——一旦 fetch 被抽成辅助函数或改用
    try/finally 形态，本断言可能变红而锁外执行的正确性并未改变。行为层面的锁外
    fetch 由下方 `test_refresh_local_mirror_fetch_runs_outside_lock` 等真实调用覆盖。
    """
    tree = ast.parse(REPOGIT.read_text(encoding="utf-8"))

    for fn_name, callee in (
        ("ensure_repo_base", "_fetch_origin"),
        ("_refresh_local_mirror", "_run_git_retry"),
        ("_ensure_issue_worktree_impl", "ensure_delivery_commit"),
    ):
        fn = _find_fn(tree, fn_name)
        spans = _repo_lock_spans(fn)
        assert spans, f"{fn_name} 应仍保留 _repo_lock 临界区（本地元数据写入必须互斥）"
        lines = _call_lines(fn, callee)
        assert lines, f"{fn_name} 中未找到 {callee} 调用（重构把网络步骤删掉了？）"
        for line in lines:
            inside = [f"{a}-{b}" for a, b in spans if a <= line <= b]
            assert not inside, (
                f"{fn_name} 第 {line} 行的 {callee} 仍在 _repo_lock({inside}) 内"
                "（结构约定：远端 fetch 应在锁外）")


def _fake_git_ok():
    import subprocess
    return subprocess.CompletedProcess([], 0, stdout="", stderr="")


def _fake_git_fail():
    import subprocess
    return subprocess.CompletedProcess([], 1, stdout="", stderr="boom")


def test_refresh_local_mirror_fetch_runs_outside_lock(monkeypatch, tmp_path):
    """行为断言：fetch 在锁外执行，set-head 在锁内执行，成功后标记 fresh。"""
    import src.domains.runtime.engine.repogit as rg

    base = tmp_path / "base.git"
    base.mkdir()
    probe = _ProbeLock()
    monkeypatch.setattr(rg, "_repo_lock", lambda _b: probe)
    monkeypatch.setattr(rg, "repo_base_dir", lambda _k: str(base))

    seen = {}

    def _fetch(cmd, **k):
        seen["fetch_held"] = probe.held
        return _fake_git_ok()

    def _set_head(cmd, **k):
        seen["sethead_held"] = probe.held
        return _fake_git_ok()

    monkeypatch.setattr(rg, "_run_git_retry", _fetch)
    monkeypatch.setattr(rg, "_run_git", _set_head)
    monkeypatch.setattr(rg, "repo_base_integrity", lambda _k: {"healthy": True})
    monkeypatch.setattr(rg, "_mark_mirror_fresh", lambda _k: seen.__setitem__("marked", True))

    assert rg._refresh_local_mirror("gitcode:o/r") is True
    assert seen.get("fetch_held") is False, "fetch 仍在 _repo_lock 内（锁内网络重活）"
    assert seen.get("sethead_held") is True, "set-head 本地写未在 _repo_lock 内"
    assert seen.get("marked") is True


def test_refresh_local_mirror_not_fresh_when_sethead_fails(monkeypatch, tmp_path):
    """R1.2 复核：set-head 失败不得标记 mirror 为 fresh。"""
    import src.domains.runtime.engine.repogit as rg

    base = tmp_path / "base.git"
    base.mkdir()
    probe = _ProbeLock()
    monkeypatch.setattr(rg, "_repo_lock", lambda _b: probe)
    monkeypatch.setattr(rg, "repo_base_dir", lambda _k: str(base))
    monkeypatch.setattr(rg, "_run_git_retry", lambda cmd, **k: _fake_git_ok())
    monkeypatch.setattr(rg, "_run_git", lambda cmd, **k: _fake_git_fail())
    marked = []
    monkeypatch.setattr(rg, "_mark_mirror_fresh", lambda _k: marked.append(_k))

    assert rg._refresh_local_mirror("gitcode:o/r") is False
    assert marked == [], "set-head 失败仍标记了 mirror fresh"


def test_refresh_local_mirror_not_fresh_when_base_vanishes(monkeypatch, tmp_path):
    """R1.2 复核：锁外 fetch 后 base 被清理（目录消失）不得标记 fresh。"""
    import src.domains.runtime.engine.repogit as rg

    base = tmp_path / "base.git"
    base.mkdir()
    probe = _ProbeLock()
    monkeypatch.setattr(rg, "_repo_lock", lambda _b: probe)
    monkeypatch.setattr(rg, "repo_base_dir", lambda _k: str(base))
    monkeypatch.setattr(rg, "_run_git_retry", lambda cmd, **k: _fake_git_ok())

    def _set_head(cmd, **k):
        # 模拟并发清理：set-head 时目录仍在，结束后 base 已消失
        import shutil
        shutil.rmtree(base, ignore_errors=True)
        return _fake_git_ok()

    monkeypatch.setattr(rg, "_run_git", _set_head)
    marked = []
    monkeypatch.setattr(rg, "_mark_mirror_fresh", lambda _k: marked.append(_k))

    assert rg._refresh_local_mirror("gitcode:o/r") is False
    assert marked == [], "base 消失后仍标记了 mirror fresh"


def test_refresh_local_mirror_not_fresh_when_base_unhealthy(monkeypatch, tmp_path):
    """R1.3 复核：目录存在但基线不完整（空/半建 base）不得标记 fresh。"""
    import src.domains.runtime.engine.repogit as rg

    base = tmp_path / "base.git"
    base.mkdir()
    probe = _ProbeLock()
    monkeypatch.setattr(rg, "_repo_lock", lambda _b: probe)
    monkeypatch.setattr(rg, "repo_base_dir", lambda _k: str(base))
    monkeypatch.setattr(rg, "_run_git_retry", lambda cmd, **k: _fake_git_ok())
    monkeypatch.setattr(rg, "_run_git", lambda cmd, **k: _fake_git_ok())
    # 目录仍在，但 repo_base_integrity 判定不健康（并发清理/重建出的空 base）
    monkeypatch.setattr(rg, "repo_base_integrity",
                        lambda _k: {"healthy": False, "reason": "not_bare"})
    marked = []
    monkeypatch.setattr(rg, "_mark_mirror_fresh", lambda _k: marked.append(_k))

    assert rg._refresh_local_mirror("gitcode:o/r") is False
    assert marked == [], "基线不健康仍标记了 mirror fresh"