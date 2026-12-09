"""Issue #4996：目标实现仓授权与开工前 fail-closed 探测。"""
from __future__ import annotations

import os
import json
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime.engine import repogit


def test_target_repos_from_env_requires_explicit_target(monkeypatch):
    monkeypatch.setenv("GRAPE_LINKED_REPOS", json.dumps([
        {"repo_key": "gitcode:a/linked", "branch": "main"},
        {"repo_key": "gitcode:a/target", "branch": "main", "target": True},
    ], ensure_ascii=False))
    assert repogit.target_linked_repos_from_env({}) == [
        {"repo_key": "gitcode:a/target", "branch": "main", "target": True}
    ]


def test_target_repo_preflight_blocks_missing_credential(monkeypatch):
    monkeypatch.setattr(repogit, "_linked_repo_token", lambda rk, env: "")
    block, worktrees = repogit.target_repo_writable_block(
        [{"repo_key": "gitcode:a/b", "branch": "main", "target": True}],
        "coding", "4996", record=False)
    assert block == {
        "_error": ("[target_repo_unavailable] gitcode:a/b 不可写或不可建树："
                   "credential_missing（任务未派发该仓库可用 git 凭据；"
                   "可在仓库设置 → 凭据 补绑仓库级 Token 或指定托管人后重跑）；"
                   "任务已在前置阶段阻断。降级交付方式：在 Issue 评论提供内联补丁。"),
        "_started": False,
        "target_repo_key": "gitcode:a/b",
        # Issue #6425：缺凭据属可修复状态，随 block 回传结构化修复入口。
        "remediation": {
            "kind": "bind_credential",
            "repo_key": "gitcode:a/b",
            "message": "仓库缺推送凭据：请补绑仓库级 Token 或指定托管人",
        },
    }
    assert worktrees == []


def test_target_repo_preflight_ignores_ordinary_linked_repo(monkeypatch):
    monkeypatch.setattr(repogit, "_linked_repo_token", lambda rk, env: "")
    block, worktrees = repogit.target_repo_writable_block(
        [{"repo_key": "gitcode:a/linked", "branch": "main"}],
        "coding", "4996", record=False)
    assert block is None
    assert worktrees == []


def test_target_repo_preflight_blocks_invalid_target_declaration(monkeypatch):
    block, worktrees = repogit.target_repo_writable_block(
        [{"repo_key": "", "target": True}], "coding", "4996", record=False)
    assert block["_started"] is False
    assert "[target_repo_unresolved]" in block["_error"]
    assert worktrees == []


def test_target_repo_preflight_allows_writable_worktree(monkeypatch):
    monkeypatch.setattr(repogit, "_linked_repo_token", lambda rk, env: "token")
    monkeypatch.setattr(repogit, "ensure_issue_worktree",
                        lambda *args, **kwargs: "/tmp/worktree")
    monkeypatch.setattr(repogit, "ensure_worktree_git_writable",
                        lambda rk, wt, token="": {"writable": True})
    block, worktrees = repogit.target_repo_writable_block(
        [{"repo_key": "gitcode:a/b", "branch": "main", "target": True}],
        "coding", "4996")
    assert block is None
    assert worktrees == [{"repo_key": "gitcode:a/b", "branch": "main",
                          "worktree_dir": "/tmp/worktree"}]
