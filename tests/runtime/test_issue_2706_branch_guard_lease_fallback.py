
import io
import os
import subprocess
import sys

import pytest

from src.domains.runtime.engine import branch_guard as bg

REPO_KEY = "gitcode:owner/repo"
BRANCH = "feat/issue-2706"
LOCK_MODULE = "src.kernel.lock"


def _clear_guard_state():
    from src.session_manager import db

    try:
        db.execute("DELETE FROM distributed_locks WHERE lock_key LIKE 'branch_guard:%'")
        db.execute("DELETE FROM branch_guard_state")
        db.commit()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _isolate_guard_state():
    _clear_guard_state()
    yield
    _clear_guard_state()


def _ref_line(branch=BRANCH, local="local-sha", remote="old-sha"):
    return f"refs/heads/{branch} {local} refs/heads/{branch} {remote}\n"


def _break_lock_import(monkeypatch):
    real_import = bg.importlib.import_module

    def _fake_import(name, *a, **k):
        if name == LOCK_MODULE:
            raise ModuleNotFoundError(f"No module named {LOCK_MODULE!r}",
                                     name=LOCK_MODULE)
        return real_import(name, *a, **k)

    monkeypatch.setattr(bg.importlib, "import_module", _fake_import)



def test_lease_holder_returns_none_when_lock_missing(monkeypatch):
    _break_lock_import(monkeypatch)
    assert bg._lease_holder("t_task") is None
    assert bg._lease_holder("") is None


def test_acquire_branch_lease_fails_closed_when_lock_missing(monkeypatch, capsys):
    _break_lock_import(monkeypatch)
    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH, expected_remote_sha="sha-1")
    assert lease["ok"] is False
    assert lease.get("degraded") is True
    assert lease.get("reason") == "guard_lock_unavailable"
    assert lease.get("reason_code") == bg.REASON_CODE_DEPENDENCY_UNAVAILABLE
    assert lease.get("lock_key") == bg.lease_key(REPO_KEY, BRANCH)
    assert lease.get("message")
    err = capsys.readouterr().err
    assert "[branch-guard] BLOCKED" in err
    assert LOCK_MODULE in err
    assert "install-worker" in err or "升级" in err


def test_acquire_fallback_covers_any_lock_init_exception(monkeypatch, capsys):

    def _boom(*a, **k):
        raise RuntimeError("lock module init exploded")

    monkeypatch.setattr(bg.importlib, "import_module", _boom)
    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)
    assert lease["ok"] is False and lease.get("degraded") is True
    err = capsys.readouterr().err
    assert "lock module init exploded" in err or "[branch-guard] BLOCKED" in err


def test_release_branch_lease_silent_when_lock_missing(monkeypatch, capsys):
    _break_lock_import(monkeypatch)
    bg.release_branch_lease(REPO_KEY, BRANCH)
    err = capsys.readouterr().err
    assert "[branch-guard] BLOCKED" in err and LOCK_MODULE in err


def test_hook_main_push_blocked_when_lock_missing(monkeypatch, capsys):
    _break_lock_import(monkeypatch)
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))
    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "ImportError" not in err or "reason_code=dependency-unavailable" in err
    assert "[branch-guard] BLOCKED" in err
    assert "reason_code=dependency-unavailable" in err



def test_hook_entry_fails_closed_on_tree_missing_kernel_lock(tmp_path):
    tree = tmp_path / "tree"
    engine = tree / "src" / "domains" / "runtime" / "engine"
    engine.mkdir(parents=True)
    for rel in ("", "domains", "domains/runtime", "domains/runtime/engine"):
        (tree / "src" / rel / "__init__.py").parent.mkdir(parents=True, exist_ok=True)
        (tree / "src" / rel / "__init__.py").write_text("", encoding="utf-8")
    (tree / "src" / "kernel").mkdir(parents=True, exist_ok=True)
    (tree / "src" / "kernel" / "__init__.py").write_text("", encoding="utf-8")
    with open(os.path.abspath(bg.__file__), encoding="utf-8") as f:
        (engine / "branch_guard.py").write_text(f.read(), encoding="utf-8")
    deps_path = os.path.join(os.path.dirname(bg.__file__), "branch_guard_deps.py")
    with open(deps_path, encoding="utf-8") as f:
        (engine / "branch_guard_deps.py").write_text(f.read(), encoding="utf-8")

    code = bg._hook_entry_code(str(tree), str(engine / "branch_guard.py"))
    r = subprocess.run([sys.executable, "-c", code, REPO_KEY],
                       input=_ref_line(), text=True, capture_output=True)
    assert r.returncode == 1, r.stderr
    assert "[branch-guard] BLOCKED" in r.stderr
    assert "分支守卫依赖缺失" in r.stderr
    assert "reason_code=dependency-unavailable" in r.stderr
    assert LOCK_MODULE not in r.stderr
    assert "install-worker" in r.stderr or "升级" in r.stderr


def test_hook_entry_fails_closed_on_tree_with_empty_kernel_lock(tmp_path):
    tree = tmp_path / "tree"
    engine = tree / "src" / "domains" / "runtime" / "engine"
    engine.mkdir(parents=True)
    for rel in ("", "domains", "domains/runtime", "domains/runtime/engine"):
        (tree / "src" / rel / "__init__.py").parent.mkdir(parents=True, exist_ok=True)
        (tree / "src" / rel / "__init__.py").write_text("", encoding="utf-8")
    (tree / "src" / "kernel").mkdir(parents=True, exist_ok=True)
    (tree / "src" / "kernel" / "__init__.py").write_text("", encoding="utf-8")
    (tree / "src" / "kernel" / "lock.py").write_text("", encoding="utf-8")
    with open(os.path.abspath(bg.__file__), encoding="utf-8") as f:
        (engine / "branch_guard.py").write_text(f.read(), encoding="utf-8")
    deps_path = os.path.join(os.path.dirname(bg.__file__), "branch_guard_deps.py")
    with open(deps_path, encoding="utf-8") as f:
        (engine / "branch_guard_deps.py").write_text(f.read(), encoding="utf-8")

    code = bg._hook_entry_code(str(tree), str(engine / "branch_guard.py"))
    r = subprocess.run([sys.executable, "-c", code, REPO_KEY],
                       input=_ref_line(), text=True, capture_output=True)
    assert r.returncode == 1, r.stderr
    assert "Traceback" not in r.stderr



def test_lease_acquire_release_roundtrip_on_normal_env():
    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH, expected_remote_sha="sha-1")
    assert lease["ok"] is True
    assert lease.get("degraded") is not True
    assert lease["holder"]
    bg.release_branch_lease(REPO_KEY, BRANCH)
    again = bg.acquire_branch_lease(REPO_KEY, BRANCH)
    assert again["ok"] is True and again.get("degraded") is not True


def test_lease_holder_composes_task_id_on_normal_env():
    holder = bg._lease_holder("t_task")
    assert holder is not None and holder.startswith("t_task:")


def test_acquire_with_lock_available_never_degrades(monkeypatch):
    first = bg.acquire_branch_lease(REPO_KEY, BRANCH)
    assert first["ok"] is True
    verdict = bg.acquire_branch_lease(REPO_KEY, BRANCH)
    assert verdict.get("degraded") is not True
    bg.release_branch_lease(REPO_KEY, BRANCH)


def test_fallback_does_not_swallow_real_blocks(monkeypatch, capsys):
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape",
                        lambda *a, **k: {"state": "merged", "number": 7,
                                         "base": "arch-weekly-11-zj"})
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))
    assert bg.hook_main([REPO_KEY]) == 1
    assert "PR #7" in capsys.readouterr().err



def test_lease_functions_use_lock_module_convergence_point():
    with open(os.path.abspath(bg.__file__), encoding="utf-8") as f:
        source = f.read()
    assert "def _lock_module(" in source, "收敛点必须存在"
    assert "from src import lock" not in source, "旧顶层导入绝迹（#2292）"
    for func in ("_lease_holder", "acquire_branch_lease", "release_branch_lease"):
        assert f"def {func}(" in source
    assert "guard_lock_unavailable" in source


def test_warn_text_pins_module_and_repair_hint():
    assert hasattr(bg, "HOOK_REPAIR_HINT")
    assert "install-worker" in bg.HOOK_REPAIR_HINT or "升级" in bg.HOOK_REPAIR_HINT
