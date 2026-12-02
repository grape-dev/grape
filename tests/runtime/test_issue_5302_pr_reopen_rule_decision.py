"""Issue #5302 批次 1 回归：PR/MR reopen 的准入判定不得被 canonical 折叠成 open。

批次 1 承诺「只读对字段、不改判定语义」，但 canonical 出口把 PR_OPENED 的动作
统一写成 ``open``，而规则表按 (event_type, action) 匹配、且默认规则里
``(pull_request_opened, reopen, allow=0)`` 是拒绝项 —— reopen 因此在 GitCode /
GitLab 上静默变成放行。本文件用真实后端 normalize + 真实默认规则表锁定判定结果。
"""
from __future__ import annotations

import json

import pytest

from src.api.db_setup import _EVENT_ACTION_FILTER_DEFAULTS
from src.domains.runtime.vcs.gitcode import GitCodeBackend
from src.domains.runtime.vcs.gitlab import GitLabBackend
from src.domains.runtime.vcs.github import GitHubBackend


def _default_rules() -> dict:
    """把启动默认规则表还原成 ``{(vcs_source, event_type): {action: rule}}``。"""
    rules: dict = {}
    for evt, act, allow, actor, req, block, side_effect in _EVENT_ACTION_FILTER_DEFAULTS:
        rules.setdefault(("", evt), {})[act] = {
            "allow": allow,
            "actor": actor,
            "require_changes": json.loads(req) if req else [],
            "block_changes": json.loads(block) if block else [],
            "handle_side_effect": side_effect,
        }
    return rules


@pytest.fixture
def real_rule_engine(monkeypatch):
    """用仓库真实默认规则表 + 维护者（user）身份求值，隔离 DB/actor 噪声。"""
    import src.api.event_rule as event_rule

    monkeypatch.setattr(event_rule, "load_event_action_rule", lambda force=False: _default_rules())
    monkeypatch.setattr(event_rule, "_get_actor", lambda payload: "user")
    return event_rule


def _gitcode_mr(action: str) -> dict:
    payload = {
        "object_kind": "merge_request",
        "object_attributes": {
            "iid": 7,
            "id": 1007,
            "action": action,
            "state": "reopened",
            "title": "t",
            "description": "d",
            "source_branch": "feature",
            "target_branch": "main",
        },
        "user": {"username": "maintainer", "name": "m"},
        "project": {"path_with_namespace": "o/r"},
        "repository": {"full_name": "o/r"},
        "changes": {"updated_at": {"previous": None, "current": "x"}},
    }
    return GitCodeBackend().normalize(
        json.dumps(payload).encode(), "Merge Request Hook")


def _gitlab_mr(action: str) -> dict:
    payload = {
        "object_kind": "merge_request",
        "user": {"username": "maintainer"},
        "project": {"path_with_namespace": "o/r"},
        "object_attributes": {
            "iid": 3,
            "id": 30,
            "action": action,
            "state": "reopened",
            "title": "t",
            "description": "d",
            "source_branch": "feature",
            "target_branch": "main",
        },
    }
    return GitLabBackend().normalize(
        json.dumps(payload).encode(), {"X-Gitlab-Event": "Merge Request Hook"})


def _github_pr(action: str) -> dict:
    payload = {
        "action": action,
        "pull_request": {"number": 5, "title": "t", "body": "b", "merged": False},
        "repository": {"full_name": "o/r"},
        "sender": {"login": "maintainer"},
    }
    return GitHubBackend().normalize(
        json.dumps(payload).encode(), "pull_request")


def test_gitcode_mr_reopen_is_still_rejected(real_rule_engine):
    evt = _gitcode_mr("reopen")
    payload = evt["payload"]
    assert payload["_raw_action"] == "reopen"
    decision = real_rule_engine.evaluate_event_action(evt["type"], payload, "gitcode")
    assert decision["decision"] == "skip", decision
    assert decision["reason"] == "action_disallowed:reopen", decision


def test_gitlab_mr_reopen_is_still_rejected(real_rule_engine):
    evt = _gitlab_mr("reopen")
    payload = evt["payload"]
    assert payload["_raw_action"] == "reopen"
    decision = real_rule_engine.evaluate_event_action(evt["type"], payload, "gitlab")
    assert decision["decision"] == "skip", decision
    assert decision["reason"] == "action_disallowed:reopen", decision


def test_gitcode_mr_open_still_allowed(real_rule_engine):
    """对照项：真正的 open 不得被 reopen 的修复连带收紧。"""
    evt = _gitcode_mr("open")
    decision = real_rule_engine.evaluate_event_action(evt["type"], evt["payload"], "gitcode")
    assert decision["decision"] == "allow", decision
    assert decision["reason"] == "allow:open", decision


def test_github_pr_reopen_keeps_existing_allow(real_rule_engine):
    """GitHub 发的是 ``reopened``，基线本就无规则命中（no_rule→放行），不得被收紧。"""
    evt = _github_pr("reopened")
    decision = real_rule_engine.evaluate_event_action(evt["type"], evt["payload"], "github")
    assert decision["decision"] in ("no_rule", "allow"), decision
