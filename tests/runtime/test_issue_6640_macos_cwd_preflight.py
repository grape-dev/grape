"""Unit tests for Issue #6640 macOS task root resolution and workspace preflight."""
from __future__ import annotations

import os
import sys
from types import ModuleType

import pytest

try:
    import aiohttp  # noqa: F401
except ImportError:
    _aiohttp = ModuleType("aiohttp")
    _aiohttp.ClientTimeout = lambda *a, **k: None
    _aiohttp.TCPConnector = lambda *a, **k: None
    _aiohttp.ClientSession = object
    _aiohttp.ClientError = Exception
    sys.modules["aiohttp"] = _aiohttp


def test_resolve_task_root_and_remap_cwd_respect_devops_workspace_dir(tmp_path, monkeypatch):
    from src.domains.runtime.engine import os_adapter

    custom_root = str(tmp_path / "my-tasks")
    monkeypatch.setenv("DEVOPS_WORKSPACE_DIR", custom_root)
    monkeypatch.delenv("CHAT_CWD_BASE", raising=False)

    assert os_adapter.resolve_task_root() == custom_root
    mapped = os_adapter.remap_cwd("/root/grape-workspaces/gitcode/org/repo/issues/1/issue")
    assert mapped == os.path.join(custom_root, "gitcode/org/repo/issues/1/issue")


def test_remap_cwd_default_uses_home_grape_workspaces(monkeypatch):
    from src.domains.runtime.engine import os_adapter

    monkeypatch.delenv("DEVOPS_WORKSPACE_DIR", raising=False)
    monkeypatch.delenv("CHAT_CWD_BASE", raising=False)

    expected = os.path.join(os_adapter.home_dir(), "grape-workspaces", "gitcode/org/repo/issues/1/issue")
    assert os_adapter.remap_cwd("/root/grape-workspaces/gitcode/org/repo/issues/1/issue") == expected


def test_preflight_task_workspace_writable_and_error_cases(tmp_path):
    from src.domains.runtime.engine.agent import WorkspacePreflightError, preflight_task_workspace

    good_dir = tmp_path / "ok-ws"
    preflight_task_workspace(str(good_dir))
    assert good_dir.is_dir()

    # Path under a regular file -> workspace_path error (not silent pass)
    file_blocker = tmp_path / "not-a-dir"
    file_blocker.write_text("x", encoding="utf-8")
    with pytest.raises(WorkspacePreflightError) as exc_info:
        preflight_task_workspace(str(file_blocker / "sub"))
    assert exc_info.value.error_type in ("workspace_path", "workspace_permission")
    assert exc_info.value.to_dict()["workspace"] == str(file_blocker / "sub")

    # Unwritable directory -> workspace_permission error
    if os.geteuid() != 0:
        ro_dir = tmp_path / "ro-ws"
        ro_dir.mkdir()
        ro_dir.chmod(0o555)
        try:
            with pytest.raises(WorkspacePreflightError) as exc_ro:
                preflight_task_workspace(str(ro_dir))
            assert exc_ro.value.error_type == "workspace_permission"
        finally:
            ro_dir.chmod(0o755)
