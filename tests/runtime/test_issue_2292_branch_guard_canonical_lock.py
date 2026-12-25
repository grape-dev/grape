
import io
import os
import re
import shlex
import subprocess
import sys

import pytest

from src.domains.runtime.engine import branch_guard as bg

REPO_KEY = "gitcode:owner/repo"
BRANCH = "feat/issue-2292"

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_INSTALL_SCRIPT = os.path.join(REPO_ROOT, "scripts", "install-worker.sh")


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



def test_kernel_lock_importable_on_canonical_layout():
    from src.kernel import lock

    assert hasattr(lock, "acquire_lock") and hasattr(lock, "renew_lock")
    assert hasattr(lock, "release_lock") and hasattr(lock, "_holder")


def test_branch_guard_source_has_no_legacy_top_level_lock_import():
    with open(os.path.abspath(bg.__file__), encoding="utf-8") as f:
        source = f.read()
    assert "from src import lock" not in source
    assert "from src.kernel import lock" in source


def test_hook_dep_modules_point_to_canonical_layout():
    assert "src.kernel.lock" in bg.HOOK_DEP_MODULES
    assert "src.lock" not in bg.HOOK_DEP_MODULES
    assert bg._missing_hook_deps() == []


def test_lease_functions_run_without_import_error():
    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH, expected_remote_sha="sha-1")
    assert lease["ok"] is True
    holder = bg._lease_holder("t_task")
    assert holder is not None and holder.startswith("t_task:")
    bg.release_branch_lease(REPO_KEY, BRANCH)



def test_installed_hook_pins_canonical_module_and_version_line(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
    assert bg.install_pre_push_hook(str(repo), REPO_KEY) is True
    hook = (repo / ".git" / "hooks" / "pre-push").read_text(encoding="utf-8")
    assert f"# hook-module-rel: {bg._hook_module_relpath()}" in hook
    assert bg._hook_module_path() not in hook
    assert bg.HOOK_VERSION_LINE in hook
    assert "src/runtime/branch_guard.py" not in hook, "旧硬编码布局路径绝迹"
    code = bg._hook_entry_code(bg._hook_root(), bg._hook_module_path())
    r = subprocess.run([sys.executable, "-c", code, REPO_KEY],
                       input="", text=True, capture_output=True)
    assert r.returncode == 0, r.stderr
    assert "fail-open" not in r.stderr


def test_hook_template_version_is_bumped_past_2028_template():
    assert bg.HOOK_TEMPLATE_VERSION != "2028-04"
    year, _, seq = bg.HOOK_TEMPLATE_VERSION.partition("-")
    assert (year, seq) > ("2028", "04"), bg.HOOK_TEMPLATE_VERSION


def test_existing_hook_usable_accepts_freshly_installed_hook(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
    assert bg.install_pre_push_hook(str(repo), REPO_KEY) is True
    hook = (repo / ".git" / "hooks" / "pre-push").read_text(encoding="utf-8")
    assert bg._existing_hook_usable(hook, REPO_KEY) is True
    assert bg._existing_hook_usable(hook, "gitcode:other/repo") is False



def test_hook_entry_code_fail_closed_with_repair_hint_when_lock_missing(tmp_path):
    fake = tmp_path / "fake_guard.py"
    fake.write_text(
        "raise ImportError(\"cannot import name 'lock' from 'src'\")\n",
        encoding="utf-8",
    )
    code = bg._hook_entry_code(str(tmp_path), str(fake))
    r = subprocess.run([sys.executable, "-c", code, REPO_KEY],
                       input="", text=True, capture_output=True)
    assert r.returncode == 1, r.stderr
    assert "[branch-guard] BLOCKED" in r.stderr
    assert "reason_code=dependency-unavailable" in r.stderr
    assert "守卫自身异常" in r.stderr
    assert "cannot import name 'lock'" not in r.stderr
    assert "ImportError" not in r.stderr
    assert "install-worker" in r.stderr or "升级" in r.stderr
    assert "Traceback" not in r.stderr


def test_hook_main_fail_closed_on_kernel_lock_import_error(monkeypatch, capsys):

    def _boom(*a, **k):
        raise ModuleNotFoundError("No module named 'src.kernel.lock'",
                                  name="src.kernel.lock")

    monkeypatch.setattr(bg, "acquire_branch_lease", _boom)
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))
    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "[branch-guard] BLOCKED" in err
    assert "reason_code=dependency-unavailable" in err
    assert "推送已阻断" in err
    assert "src.kernel.lock" not in err


def test_hook_main_missing_dependency_reports_repair_hint(monkeypatch, capsys):
    real_import = bg.importlib.import_module

    def _fake_import(name, *a, **k):
        if name == "src.kernel.lock":
            raise ImportError("No module named 'src.kernel.lock'")
        return real_import(name, *a, **k)

    monkeypatch.setattr(bg.importlib, "import_module", _fake_import)
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))
    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "分支守卫依赖缺失" in err and "推送已阻断" in err
    assert "reason_code=dependency-unavailable" in err
    assert "src.kernel.lock" not in err
    assert "install-worker" in err or "升级" in err


def test_hook_entry_code_fail_closed_on_tree_missing_kernel_lock(tmp_path):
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
    assert "reason_code=dependency-unavailable" in r.stderr
    assert "分支守卫依赖缺失" in r.stderr
    assert "src.kernel.lock" not in r.stderr
    assert "install-worker" in r.stderr or "升级" in r.stderr


def test_hook_main_still_blocks_on_lease_conflict(monkeypatch, capsys):
    monkeypatch.setattr(
        bg, "acquire_branch_lease",
        lambda *a, **k: {"ok": False, "reason": "branch_locked",
                         "message": "分支被他人占用"},
    )
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))
    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "[branch-guard]" in err and "分支被他人占用" in err


def test_hook_main_still_blocks_when_pr_already_merged(monkeypatch, capsys):
    monkeypatch.setattr(bg, "acquire_branch_lease", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(bg, "release_branch_lease", lambda *a, **k: None)
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape",
                        lambda *a, **k: {"state": "merged", "number": 42,
                                         "base": "arch-weekly-11-zj"})
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(_ref_line()))
    assert bg.hook_main([REPO_KEY]) == 1
    assert "PR #42" in capsys.readouterr().err



def test_install_worker_smoke_checks_lock_alias_and_branch_guard():
    with open(_INSTALL_SCRIPT, encoding="utf-8") as f:
        text = f.read()
    assert '"src.kernel.lock"' in text
    assert '"src.domains.runtime.engine.branch_guard"' in text
    assert '"src.lock"' in text, "旧别名 src.lock 仍需可导入（存量导入方）"
    assert "src.observability.otel" not in text
    assert '"src.kernel.otel"' in text


def _smoke_func_source():
    with open(_INSTALL_SCRIPT, encoding="utf-8") as f:
        text = f.read()
    m = re.search(r"_smoke_check\(\) \{.*?\n\}", text, re.S)
    assert m, "install-worker.sh _smoke_check not found"
    return m.group(0)


def _run_smoke(install_dir, tmp_path):
    venv_dir = tmp_path / "venv"
    venv_bin = venv_dir / "bin"
    venv_bin.mkdir(parents=True, exist_ok=True)
    fake_py = venv_bin / "python"
    fake_py.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n',
                       encoding="utf-8")
    fake_py.chmod(0o755)
    sh = "\n".join([
        f"VENV={shlex.quote(str(venv_dir))}",
        f"INSTALL_DIR={shlex.quote(str(install_dir))}",
        'log() { echo "[log] $*"; }',
        _smoke_func_source(),
        "_smoke_check; rc=$?",
        'echo "smoke_rc=$rc"',
    ])
    r = subprocess.run(["bash", "-c", sh], capture_output=True, text=True,
                       cwd=str(tmp_path))
    return r.stdout + r.stderr


def _write_pkg_skeleton(install_dir):
    src = install_dir / "src"
    engine = src / "domains" / "runtime" / "engine"
    engine.mkdir(parents=True, exist_ok=True)
    (src / "kernel").mkdir(parents=True, exist_ok=True)
    (src / "kernel" / "__init__.py").write_text("", encoding="utf-8")
    real_init = os.path.join(REPO_ROOT, "src", "__init__.py")
    with open(real_init, encoding="utf-8") as f:
        (src / "__init__.py").write_text(f.read(), encoding="utf-8")
    (src / "kernel" / "config.py").write_text("X = 1\n", encoding="utf-8")
    (src / "kernel" / "session_manager.py").write_text("X = 1\n", encoding="utf-8")
    (src / "kernel" / "otel.py").write_text("X = 1\n", encoding="utf-8")
    vcs = src / "domains" / "runtime" / "vcs"
    vcs.mkdir(parents=True, exist_ok=True)
    (vcs / "__init__.py").write_text("", encoding="utf-8")
    (vcs / "api_client.py").write_text("X = 1\n", encoding="utf-8")
    for rel in ("domains", "domains/runtime", "domains/runtime/engine"):
        (src / rel / "__init__.py").write_text("", encoding="utf-8")
    (engine / "agent.py").write_text("X = 1\n", encoding="utf-8")
    return src


def test_smoke_check_rejects_package_missing_kernel_lock(tmp_path):
    install_dir = tmp_path / "grape"
    install_dir.mkdir()
    _write_pkg_skeleton(install_dir)
    out = _run_smoke(install_dir, tmp_path)
    assert "smoke_rc=1" in out
    assert "Upgrade rejected" in out and "src.kernel.lock" in out


def test_smoke_check_rejects_package_missing_branch_guard(tmp_path):
    install_dir = tmp_path / "grape"
    install_dir.mkdir()
    src = _write_pkg_skeleton(install_dir)
    (src / "kernel" / "lock.py").write_text("", encoding="utf-8")
    out = _run_smoke(install_dir, tmp_path)
    assert "smoke_rc=1" in out
    assert "Upgrade rejected" in out and "branch_guard" in out


def test_smoke_check_passes_on_complete_package(tmp_path):
    install_dir = tmp_path / "grape"
    install_dir.mkdir()
    src = _write_pkg_skeleton(install_dir)
    (src / "kernel" / "lock.py").write_text("X = 1\n", encoding="utf-8")
    (src / "domains" / "runtime" / "engine" / "branch_guard.py").write_text(
        "X = 1\n", encoding="utf-8")
    out = _run_smoke(install_dir, tmp_path)
    assert "smoke_rc=0" in out and "smoke check passed" in out



def test_worker_package_manifest_ships_canonical_lock():
    from src.kernel.worker_package import MANIFEST, ROOT
    assert "src/__init__.py" in MANIFEST
    assert "src/kernel/" in MANIFEST
    assert os.path.isfile(os.path.join(ROOT, "src", "kernel", "lock.py"))
