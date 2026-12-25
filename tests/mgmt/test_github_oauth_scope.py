import json
from pathlib import Path

import pytest

CONFIGS = ("configs/oauth-providers.json", "configs/oauth-providers.example.json")


def _github_scope(path: str) -> str:
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    return ((cfg.get("github") or {}).get("scope") or "")


@pytest.mark.parametrize("path", CONFIGS)
def test_github_scope_includes_repo(path):
    scope = _github_scope(path)
    assert "repo" in scope.split(), (
        f"{path}: github OAuth scope 缺 repo → 登录后 /user/repos 列不出私仓，"
        f"仓库页空。当前 scope={scope!r}")


@pytest.mark.parametrize("path", CONFIGS)
def test_github_scope_includes_workflow(path):
    scope = _github_scope(path)
    assert "workflow" in scope.split(), (
        f"{path}: github OAuth scope 缺 workflow → 含 .github/workflows 的推送被 "
        f"GitHub 拒绝（Issue #4301）。当前 scope={scope!r}")


@pytest.mark.parametrize("path", CONFIGS)
def test_github_scope_includes_repo_hook_admin(path):
    scope = _github_scope(path)
    assert "admin:repo_hook" in scope.split(), (
        f"{path}: github OAuth scope 缺 admin:repo_hook → webhook 建/改失败。"
        f"当前 scope={scope!r}")

