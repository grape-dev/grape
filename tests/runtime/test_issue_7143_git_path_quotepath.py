"""Issue #7143：非 ASCII 路径在 git ls-tree 比对中不得被 core.quotePath 转义。"""
import os
import subprocess

import pytest


@pytest.fixture(autouse=True)
def _tmp_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path))
    monkeypatch.setattr("src.domains.runtime.project_info.builder.WORKSPACE_DIR",
                        str(tmp_path))
    yield tmp_path


def _git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True)


def test_project_info_tree_paths_keep_non_ascii_names(tmp_path):
    from src.domains.runtime.project_info import builder as b
    from src.kernel.repo_key import workspace_repo_dir

    repo_key = "gitcode:org/test"
    src = tmp_path / "src"
    src.mkdir()
    _git(src, "init", "-b", "main")
    _git(src, "config", "user.email", "test@example.com")
    _git(src, "config", "user.name", "Test User")
    (src / "文档").mkdir()
    (src / "文档" / "说明 文档.md").write_text("x\n", encoding="utf-8")
    (src / "模块").mkdir()
    (src / "模块" / "入口 文件.py").write_text("x = 1\n", encoding="utf-8")
    (src / "readme.md").write_text("x\n", encoding="utf-8")
    _git(src, "add", "-A")
    _git(src, "commit", "-m", "init")

    base = os.path.join(workspace_repo_dir(repo_key), "codebase")
    os.makedirs(base, exist_ok=True)
    _git(base, "init", "--bare")
    _git(src, "push", base, "main:refs/remotes/origin/main")

    assert set(b._git_tree_paths(repo_key)) == {"文档", "模块", "readme.md"}
    assert set(b._git_tree_paths_full(repo_key)) == {
        "文档/说明 文档.md", "模块/入口 文件.py", "readme.md",
    }


def test_org_content_migration_restores_non_ascii_paths(tmp_path):
    from src.domains.mgmt import org_context_repo as ocr

    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-b", "main", "--bare", str(remote))
    seed = tmp_path / "seed"
    _git(tmp_path, "init", "-b", "main", str(seed))
    _git(seed, "remote", "add", "origin", str(remote))
    _git(seed, "config", "user.email", "test@example.com")
    _git(seed, "config", "user.name", "Test User")
    (seed / "knowledge").mkdir()
    (seed / "knowledge" / "中文 内容.md").write_text("知识内容\n", encoding="utf-8")
    (seed / "docs").mkdir()
    (seed / "docs" / "政策 v1.md").write_text("policy\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "legacy content")
    _git(seed, "branch", "grape-repo-knowledge")
    _git(seed, "push", "origin", "main", "grape-repo-knowledge")

    work = tmp_path / "work"
    _git(tmp_path, "clone", str(remote), str(work))

    def _run(args, **kwargs):
        return subprocess.run(
            ["git", *args], capture_output=True, text=True,
            timeout=kwargs.get("timeout", 120))

    assert ocr._ensure_content_branch(str(work), run=_run, token="", scheme="")
    assert (work / "knowledge" / "中文 内容.md").read_text(
        encoding="utf-8") == "知识内容\n"
    assert (work / "docs" / "政策 v1.md").read_text(
        encoding="utf-8") == "policy\n"