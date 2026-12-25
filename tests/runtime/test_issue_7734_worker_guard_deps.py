"""Issue #7734：worker 发行包守卫依赖完整性与构建期 import 冒烟回归。"""

import io
import os
import tarfile

import pytest

from src.domains.runtime.engine import branch_guard as bg
from src.kernel import hook_deps as hd
from src.kernel import worker_package as wp

REPO_KEY = "gitcode:owner/repo"


def _make_pkg_tar(path, src_dirs=("kernel", "api", "domains")):
    """用真实仓库 src 子树构造一个 grape-worker tar。"""
    root = os.path.dirname(wp.__file__)
    src_root = os.path.dirname(root)
    with tarfile.open(path, "w:gz") as tar:
        tar.add(os.path.join(src_root, "__init__.py"),
                arcname="grape-worker/src/__init__.py")
        for d in src_dirs:
            tar.add(os.path.join(src_root, d), arcname=f"grape-worker/src/{d}")


def test_hook_dep_modules_are_single_sourced_in_kernel():
    assert hd.HOOK_DEP_MODULES == ("src.kernel.lock", "src.kernel.session_manager")
    assert bg.HOOK_DEP_MODULES is hd.HOOK_DEP_MODULES
    assert wp.HOOK_DEP_MODULES is hd.HOOK_DEP_MODULES


def test_worker_import_coverage_covers_hook_dep_modules():
    for name in hd.HOOK_DEP_MODULES:
        assert name in wp.WORKER_REQUIRED_IMPORTS
    wp.assert_worker_import_coverage()
    manifest_without_kernel = [m for m in wp.MANIFEST if m != "src/kernel/"]
    with pytest.raises(RuntimeError) as ei:
        wp.assert_worker_import_coverage(manifest=manifest_without_kernel)
    msg = str(ei.value)
    assert "src.kernel.lock" in msg
    assert "src.kernel.session_manager" in msg


def test_closure_smoke_passes_on_complete_package(tmp_path):
    pkg = str(tmp_path / "good.tar.gz")
    _make_pkg_tar(pkg)
    wp._verify_hook_dep_closure(pkg)  # 不抛即通过


def test_closure_smoke_rejects_package_missing_guard_dependency(tmp_path):
    pkg = str(tmp_path / "bad.tar.gz")
    _make_pkg_tar(pkg, src_dirs=("api", "domains"))
    with pytest.raises(RuntimeError) as ei:
        wp._verify_hook_dep_closure(pkg)
    assert "src.kernel.lock" in str(ei.value)


def test_closure_smoke_rejects_package_without_src_tree(tmp_path):
    pkg = str(tmp_path / "empty.tar.gz")
    with tarfile.open(pkg, "w:gz") as tar:
        info = tarfile.TarInfo("grape-worker/VERSION")
        info.size = 0
        tar.addfile(info, io.BytesIO(b""))
    with pytest.raises(RuntimeError):
        wp._verify_hook_dep_closure(pkg)


def test_missing_guard_dependency_blocks_with_file_location(monkeypatch, capsys, caplog):
    import importlib
    import logging

    real_import = importlib.import_module

    def _fake_import(name, *a, **k):
        if name == "src.kernel.lock":
            raise ImportError("cannot import name lock from src.kernel")
        return real_import(name, *a, **k)

    monkeypatch.setattr(bg.importlib, "import_module", _fake_import)
    monkeypatch.setattr(bg.sys, "stdin",
                        io.StringIO("refs/heads/topic-7734 l-sha refs/heads/topic-7734 r-sha\n"))
    with caplog.at_level(logging.WARNING, logger=bg.log.name):
        assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "分支守卫依赖缺失" in err and "推送已阻断" in err
    assert "src/kernel/lock.py" in err
    assert "reason_code=dependency-unavailable" in err
    assert "src.kernel.lock" not in err
    assert "cannot import name lock" not in err
    assert "src.kernel.lock" in caplog.text


def test_complete_guard_dependencies_run_push_verification(monkeypatch, capsys):
    assert bg._missing_hook_deps() == []
    calls = []

    def _check(*a, **k):
        calls.append("check_push_allowed")
        return {"allowed": True, "reason": "ok", "message": ""}

    monkeypatch.setattr(bg, "acquire_branch_lease",
                        lambda *a, **k: {"ok": True, "lock_key": "k", "holder": "h"})
    monkeypatch.setattr(bg, "release_branch_lease", lambda *a, **k: None)
    monkeypatch.setattr(bg, "reconcile_pending", lambda *a, **k: "")
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape",
                        lambda *a, **k: {"state": "open", "number": 1, "base": "dev"})
    monkeypatch.setattr(bg, "check_push_allowed", _check)
    monkeypatch.setattr(bg, "record_pending_push", lambda *a, **k: {})
    monkeypatch.setattr(bg.sys, "stdin",
                        io.StringIO("refs/heads/topic-7734 l-sha refs/heads/topic-7734 r-sha\n"))
    assert bg.hook_main([REPO_KEY]) == 0
    err = capsys.readouterr().err
    assert calls == ["check_push_allowed"]
    assert "guard=passed" in err
    assert "分支守卫依赖缺失" not in err
    assert "guard_dependency_unavailable" not in err