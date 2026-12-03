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


def _github_pr_push(action: str, before: str, after: str) -> dict:
    """真实 GitHub pull_request 载荷形态：顶层 before/after，无 commits 数组。"""
    payload = {
        "action": action,
        "before": before,
        "after": after,
        "number": 42,
        "pull_request": {
            "number": 42,
            "title": "t",
            "body": "b",
            "merged": False,
            "state": "open",
            "user": {"login": "hu-qi"},
            "head": {"ref": "feat", "sha": after},
            "base": {"ref": "main"},
            "commits": 2,
        },
        "repository": {"full_name": "o/r"},
        "sender": {"login": "hu-qi"},
    }
    return GitHubBackend().normalize(json.dumps(payload).encode(), "pull_request")


def test_github_pr_synchronize_with_new_commit_is_not_skipped(real_rule_engine):
    """GitHub 真推新提交（synchronize）不得被判「无新提交」而跳过复审。

    canonical 出口把 synchronize 归一成 update，闸门原先只认 commits/oldrev，
    GitHub 两者都没有 → skip:no_commit_on_pr_update（基线是 no_rule 放行）。
    """
    evt = _github_pr_push("synchronize", "a" * 40, "b" * 40)
    payload = evt["payload"]
    assert payload["_raw_action"] == "synchronize"
    assert payload["_canonical_action"] == "update"
    decision = real_rule_engine.evaluate_event_action(evt["type"], payload, "github")
    assert decision["reason"] != "no_commit_on_pr_update", decision
    assert decision["decision"] == "allow", decision


def test_github_pr_metadata_edit_keeps_baseline_decision(real_rule_engine):
    """纯元数据编辑（edited）保持基线判定：保留原动词 → 无规则命中 → 放行。

    基线（dev）对 GitHub ``edited`` 是 no_rule 放行；canonical 折叠成 ``update``
    后会落进 ``no_commit_on_pr_update`` 门变 skip，属判定语义变化（架构守护 B-1）。
    """
    evt = _github_pr_push("edited", "a" * 40, "a" * 40)
    payload = evt["payload"]
    assert payload["_raw_action"] == "edited"
    decision = real_rule_engine.evaluate_event_action(evt["type"], payload, "github")
    assert decision["reason"] != "no_commit_on_pr_update", decision
    assert decision["decision"] in ("no_rule", "allow"), decision


def test_github_pr_review_actions_keep_baseline_decision(real_rule_engine):
    """GitHub review 事件（submitted/edited/dismissed）保持基线放行，不被 review=0 规则收紧。"""
    for action in ("submitted", "edited", "dismissed"):
        payload = {
            "action": action,
            "review": {"state": "approved"},
            "pull_request": {"number": 42, "title": "t", "merged": False},
            "repository": {"full_name": "o/r"},
            "sender": {"login": "hu-qi"},
        }
        evt = GitHubBackend().normalize(json.dumps(payload).encode(), "pull_request_review")
        assert evt["type"] == "pull_request_review", (action, evt["type"])
        assert evt["payload"]["_canonical_action"] == action, evt["payload"]
        decision = real_rule_engine.evaluate_event_action(evt["type"], evt["payload"], "github")
        assert decision["decision"] in ("no_rule", "allow"), (action, decision)
