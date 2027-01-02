"""Regression tests for Issue #6640 task root resolution and workspace preflight."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_resolve_task_root_priority_and_engine_skill_dirs_isolated(tmp_path, monkeypatch):
    from src.domains.runtime.engine import os_adapter

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(os_adapter, "home_dir", lambda: str(home))
    monkeypatch.delenv("DEVOPS_WORKSPACE_DIR", raising=False)
    monkeypatch.delenv("CHAT_CWD_BASE", raising=False)
    monkeypatch.setenv("RUNTIME_EXTRA_SKILL_DIRS", str(tmp_path / "engine-skills"))
    monkeypatch.setenv("RUNTIME_ENGINE", "opencode")

    assert os_adapter.resolve_task_root() == str(home / "grape-workspaces")

    chat_root = tmp_path / "chat-root"
    monkeypatch.setenv("CHAT_CWD_BASE", str(chat_root))
    assert os_adapter.resolve_task_root() == str(chat_root)

    devops_root = tmp_path / "devops-root"
    monkeypatch.setenv("DEVOPS_WORKSPACE_DIR", str(devops_root))
    assert os_adapter.resolve_task_root() == str(devops_root)

    explicit_root = tmp_path / "explicit-root"
    assert os_adapter.resolve_task_root(str(explicit_root)) == str(explicit_root)


def test_remap_cwd_uses_task_root_before_local_home_and_prefix_map(tmp_path, monkeypatch):
    from src.domains.runtime.engine import os_adapter
    from src.domains.runtime.engine import agent

    monkeypatch.setattr(os_adapter, "home_dir", lambda: "/root")
    monkeypatch.delenv("RUNTIME_CWD_PREFIX_MAP", raising=False)
    custom_root = str(tmp_path / "my-tasks")
    monkeypatch.setenv("DEVOPS_WORKSPACE_DIR", custom_root)
    monkeypatch.delenv("CHAT_CWD_BASE", raising=False)

    expected = os.path.join(custom_root, "gitcode/org/repo/issues/1/issue")
    assert os_adapter.remap_cwd("/root/grape-workspaces/gitcode/org/repo/issues/1/issue") == expected
    assert agent._remap_cwd("/root/grape-workspaces/gitcode/org/repo/issues/1/issue") == expected

    monkeypatch.delenv("DEVOPS_WORKSPACE_DIR", raising=False)
    monkeypatch.setenv("CHAT_CWD_BASE", str(tmp_path / "chat-root"))
    assert os_adapter.remap_cwd("/home/other/grape-workspaces/issues/2").startswith(
        str(tmp_path / "chat-root"))

    monkeypatch.delenv("CHAT_CWD_BASE", raising=False)
    monkeypatch.setenv("RUNTIME_CWD_PREFIX_MAP", "/srv/old=/mnt/new,/root=/Users/mac")
    assert os_adapter.remap_cwd("/srv/old/tasks/3") == "/mnt/new/tasks/3"
    assert os_adapter.remap_cwd("/root/grape-workspaces/x") == "/Users/mac/grape-workspaces/x"
    assert os_adapter.remap_cwd("/rootfoo/x") == "/rootfoo/x"
    assert os_adapter.remap_cwd("/home/grape/chat/repo") == "/root/chat/repo"


def test_remap_cwd_prefix_map_expands_env_vars(monkeypatch):
    from src.domains.runtime.engine import os_adapter

    monkeypatch.setattr(os_adapter, "home_dir", lambda: "/Users/mac")
    monkeypatch.setenv("HOME", "/Users/mac")
    monkeypatch.setenv("RUNTIME_CWD_PREFIX_MAP", "/root=$HOME")
    assert os_adapter.remap_cwd("/root/grape-workspaces/x") == "/Users/mac/grape-workspaces/x"


def test_remap_cwd_requires_directory_boundary_after_workspace_marker(monkeypatch):
    from src.domains.runtime.engine import os_adapter

    monkeypatch.setattr(os_adapter, "home_dir", lambda: "/Users/mac")
    monkeypatch.setattr(os_adapter, "_IS_WINDOWS", False)
    monkeypatch.delenv("RUNTIME_CWD_PREFIX_MAP", raising=False)
    monkeypatch.setenv("DEVOPS_WORKSPACE_DIR", "/Users/mac/grape-workspaces")
    monkeypatch.delenv("CHAT_CWD_BASE", raising=False)

    assert os_adapter.remap_cwd("/Users/mac/grape-workspaces-old/issues/1") == \
        "/Users/mac/grape-workspaces-old/issues/1"
    assert os_adapter.remap_cwd("/Users/mac/grape-workspaces2/x") == \
        "/Users/mac/grape-workspaces2/x"
    assert os_adapter.remap_cwd("/root/grape-workspaces/issues/1") == \
        "/Users/mac/grape-workspaces/issues/1"

    monkeypatch.setattr(os_adapter, "_IS_WINDOWS", True)
    assert os_adapter.remap_cwd("/Users/mac/grape-workspaces-old/issues/1") == \
        "/Users/mac/grape-workspaces-old/issues/1"
    assert os_adapter.remap_cwd("/Users/mac/grape-workspaces2/x") == \
        "/Users/mac/grape-workspaces2/x"


def test_remap_cwd_posix_branch_keeps_forward_slashes_on_windows_host(monkeypatch):
    from src.domains.runtime.engine import os_adapter

    monkeypatch.delenv("DEVOPS_WORKSPACE_DIR", raising=False)
    monkeypatch.delenv("CHAT_CWD_BASE", raising=False)
    monkeypatch.delenv("RUNTIME_CWD_PREFIX_MAP", raising=False)
    monkeypatch.setattr(os_adapter.os, "sep", "\\")
    monkeypatch.setattr(os_adapter, "_IS_WINDOWS", False)
    monkeypatch.setattr(os_adapter, "home_dir", lambda: "\\home\\testuser")
    monkeypatch.setattr(os_adapter, "resolve_task_root",
                        lambda workspace_dir="": "\\home\\testuser\\grape-workspaces")

    marker = "/home/otheruser/grape-workspaces/issues/1/coding"
    assert os_adapter.remap_cwd(marker) == "/home/testuser/grape-workspaces/issues/1/coding"
    assert os_adapter.remap_cwd("/home/grape/chat/repo") == "/home/testuser/chat/repo"


def test_remap_cwd_maps_legacy_home_prefixes_when_home_differs(monkeypatch):
    from src.domains.runtime.engine import os_adapter

    monkeypatch.setattr(os_adapter, "home_dir", lambda: "/Users/mac")
    monkeypatch.delenv("DEVOPS_WORKSPACE_DIR", raising=False)
    monkeypatch.delenv("CHAT_CWD_BASE", raising=False)
    monkeypatch.delenv("RUNTIME_CWD_PREFIX_MAP", raising=False)

    assert os_adapter.remap_cwd("/home/grape/chat/repo") == "/Users/mac/chat/repo"
    assert os_adapter.remap_cwd("/root/other/repo") == "/Users/mac/other/repo"
    assert os_adapter.remap_cwd("/Users/mac/project") == "/Users/mac/project"


def test_task_root_consumers_share_expanded_resolution(tmp_path, monkeypatch):
    from src.domains.runtime.engine import metrics_collect
    from src.kernel.workspace_paths import resolve_task_root

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("DEVOPS_WORKSPACE_DIR", "$HOME/task-root")
    monkeypatch.delenv("CHAT_CWD_BASE", raising=False)
    expected = str(home / "task-root")

    assert resolve_task_root() == expected
    assert metrics_collect._disk_capacity_path() == expected

    script = Path(__file__).resolve().parents[2] / "scripts" / "go_toolchain_probe.py"
    spec = importlib.util.spec_from_file_location("go_toolchain_probe_6640", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    seen = {}
    monkeypatch.setattr(mod, "collect_reports",
                        lambda root, go_bin: seen.setdefault("root", root) and [])
    assert mod.main(["--json"]) == 0
    assert seen["root"] == expected

    root = Path(__file__).resolve().parents[2]
    for rel in ("scripts/start-worker.sh", "scripts/install-worker.sh",
                "scripts/grape-systemd-run.sh",
                "deploy/systemd/grape-worker-server.service"):
        lines = (root / rel).read_text(encoding="utf-8").splitlines()
        probe_dir_lines = [
            line for line in lines
            if "--dir" in line and ("probe" in line.lower() or "_GO_PROBE" in line)
        ]
        assert not probe_dir_lines, f"{rel}: {probe_dir_lines}"


def test_workspace_preflight_redacts_dynamic_exception_text(tmp_path, monkeypatch):
    from src.domains.runtime.engine import dependency_check as dc
    from src.domains.runtime.agents import failure_info as fi

    root = tmp_path / "tasks"
    root.mkdir()
    monkeypatch.setenv("DEVOPS_WORKSPACE_DIR", str(root))
    monkeypatch.delenv("CHAT_CWD_BASE", raising=False)
    cwd = root / "blocked"
    secret = "token=abc123secret"
    real_makedirs = os.makedirs

    def fake_makedirs(path, exist_ok=False):
        if os.path.abspath(str(path)) == os.path.abspath(str(cwd)):
            raise PermissionError(secret)
        return real_makedirs(path, exist_ok=exist_ok)

    monkeypatch.setattr(dc.os, "makedirs", fake_makedirs)
    with pytest.raises(dc.DependencyError) as exc_info:
        dc.validate_workspace_execution_env(
            _task(str(cwd)), {"GRAPE_GIT_WRITABLE": "true"})
    payload = dc.workspace_preflight_failure(exc_info.value)
    assert "abc123secret" not in json.dumps(payload, ensure_ascii=False)

    info = fi.failure_info_for_exit(
        None, str(exc_info.value), -1, error_frames=payload["error_frames"])
    assert "abc123secret" not in json.dumps(info, ensure_ascii=False)


def _task(cwd, agent="coding"):
    return {"id": "t-6640", "agent_type": agent, "issue_id": "issue-6640", "cwd": cwd}


def test_workspace_preflight_passes_writable_and_structured_path_failure(tmp_path, monkeypatch):
    from src.domains.runtime.agents import failure_info as fi
    from src.domains.runtime.engine.dependency_check import (
        DependencyError,
        validate_workspace_execution_env,
        workspace_preflight_failure,
    )

    root = tmp_path / "tasks"
    monkeypatch.setenv("DEVOPS_WORKSPACE_DIR", str(root))
    monkeypatch.delenv("CHAT_CWD_BASE", raising=False)
    monkeypatch.delenv("RUNTIME_CWD_PREFIX_MAP", raising=False)

    good_cwd = root / "gitcode/org/repo/issues/1/issue"
    (good_cwd / ".skills").mkdir(parents=True)
    (good_cwd / ".skills" / "SKILL.md").write_text("# ok", encoding="utf-8")
    validate_workspace_execution_env(
        _task(str(good_cwd)), {"GRAPE_GIT_WRITABLE": "true"})

    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    bad_cwd = str(blocker / "sub")
    with pytest.raises(DependencyError) as exc_info:
        validate_workspace_execution_env(
            _task(bad_cwd), {"GRAPE_GIT_WRITABLE": "true"})
    we = exc_info.value.workspace_error
    assert we["error_type"] == "workspace_path"
    assert we["path"] == bad_cwd
    assert we["root"] == str(root)
    assert we["expected"]
    assert we["actual"]

    payload = workspace_preflight_failure(exc_info.value)
    assert payload["_error_code"] == "workspace_path"
    info = fi.failure_info_for_exit(
        None, str(exc_info.value), -1, error_frames=payload["error_frames"])
    assert info["phase"] == "workspace"
    assert info["error_type"] == "workspace_path"
    assert info["error_code"] == "workspace_path"
    assert info["error_type"] != "ProcessKilled"
    assert info["workspace_error"]["root"] == str(root)
    assert info["workspace_error"]["path"] == bad_cwd
    assert info["path"] == bad_cwd
    assert fi.parse_failure_info(fi.failure_info_json(info))["workspace_error"]["path"] == bad_cwd


def test_workspace_preflight_reports_permission_and_unreadable_skill_md(tmp_path, monkeypatch):
    from src.domains.runtime.engine import dependency_check as dc

    root = tmp_path / "tasks"
    monkeypatch.setenv("DEVOPS_WORKSPACE_DIR", str(root))
    monkeypatch.delenv("CHAT_CWD_BASE", raising=False)

    cwd = root / "issue"
    skill_dir = cwd / ".skills"
    skill_dir.mkdir(parents=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text("# skill", encoding="utf-8")

    real_access = os.access

    def fake_access(path, mode):
        if os.path.abspath(str(path)) == os.path.abspath(str(skill_md)):
            return False
        return real_access(path, mode)

    monkeypatch.setattr(dc.os, "access", fake_access)
    with pytest.raises(dc.DependencyError) as exc_info:
        dc.validate_workspace_execution_env(
            _task(str(cwd)), {"GRAPE_GIT_WRITABLE": "true"})
    we = exc_info.value.workspace_error
    assert we["error_type"] == "workspace_permission"
    assert we["permission"] == "read"
    assert we["path"] == str(skill_md)

    def fake_unwritable(path, mode):
        if os.path.abspath(str(path)) == os.path.abspath(str(cwd)):
            return False
        return real_access(path, mode)

    monkeypatch.setattr(dc.os, "access", fake_unwritable)
    with pytest.raises(dc.DependencyError) as exc_perm:
        dc.validate_workspace_execution_env(
            _task(str(cwd)), {"GRAPE_GIT_WRITABLE": "true"})
    assert exc_perm.value.workspace_error["error_type"] == "workspace_permission"
    assert exc_perm.value.workspace_error["permission"] == "write"


def test_workspace_preflight_skips_non_git_task_without_cwd():
    from src.domains.runtime.engine.dependency_check import validate_workspace_execution_env

    validate_workspace_execution_env(
        {"id": "t", "agent_type": "chat"},
        {"GRAPE_GIT_WORKSPACE_MISSING": "true"})


def test_execute_task_impl_preflight_failure_returns_workspace_error_and_clears_marker(tmp_path, monkeypatch):
    from src.domains.runtime.agents import executor
    from src.domains.runtime.engine import agent as ra

    root = tmp_path / "tasks"
    root.mkdir()
    marker_dir = tmp_path / "active"
    monkeypatch.setattr(executor, "_active_marker_dir", lambda: str(marker_dir))
    monkeypatch.setenv("DEVOPS_WORKSPACE_DIR", str(root))
    monkeypatch.delenv("CHAT_CWD_BASE", raising=False)
    monkeypatch.delenv("RUNTIME_CWD_PREFIX_MAP", raising=False)

    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    bad_cwd = str(blocker / "sub")
    task = {"id": "t-6640", "agent_type": "chat", "prompt": "ping", "cwd": bad_cwd}

    res = asyncio.run(ra._execute_task_impl(SimpleNamespace(), task, engine_name="codex"))

    assert res["_started"] is False
    assert res["error_type"] == "workspace_path"
    assert res["workspace_error"]["path"] == bad_cwd
    assert res["_error_code"] == "workspace_path"
    assert not (marker_dir / executor._marker_name("t-6640")).exists()
