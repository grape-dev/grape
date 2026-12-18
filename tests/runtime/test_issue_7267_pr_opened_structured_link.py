# -*- coding: utf-8 -*-
"""Issue #7267：pull_request_opened 只按结构化关联绑定 Issue。

样本 PR #4090 的正文提到「PR #4078」，而 #4078 是已关闭的无关 Issue。正文里的
任意 ``#N`` 是背景引用，只能作提示，不得成为绑定依据；绑定来源收敛为结构化关联
（``inner_issue_nums`` / ``close_related_issue`` 关系 / closing、linked 列表）与
声明式回退（``fixes/closes #N``）。无结构化关联时显式降级：不注入 ISSUE_NUMBER、
不派发 issue 场景、不按正文编号准备工作区，并记录降级原因。
"""
import json
import logging
import uuid
from unittest.mock import patch

import pytest

from src.domains.runtime.pipeline.event_pipeline import (
    _inject_issue_pr_env,
    resolve_pr_issue_id,
)
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:owner/repo"
PR = 4090
UNRELATED = 4078


def _payload(*, body="", title="feat: work", branch="feat/x", **extra):
    obj = {"iid": PR, "number": PR, "title": title, "source_branch": branch,
           "description": body}
    payload = {
        "object_attributes": obj,
        "pull_request": {"number": PR, "title": title,
                         "head": {"ref": branch}, "body": body},
        "repository": {"full_name": "owner/repo"},
    }
    payload.update(extra)
    return payload


class _Client:
    def __init__(self, detail=None, linked=None):
        self.detail = detail or {"title": "plain", "head": {"ref": "feat/x"}, "body": ""}
        self.linked = linked or []

    def get_pr(self, _n):
        return self.detail

    def pr_linked_issues(self, _n):
        return self.linked


def _patch_client(monkeypatch, detail=None, linked=None):
    monkeypatch.setattr(
        "src.domains.runtime.vcs.api_client.create_client",
        lambda repo_key, token="": _Client(detail, linked),
    )


class TestBodyTextIsHintOnly:
    def test_unrelated_body_number_is_not_a_binding(self):
        payload = _payload(body=f"重建说明：原 PR #{UNRELATED} 被关闭；参考 #{UNRELATED}。")
        assert resolve_pr_issue_id(payload) == ""

    def test_body_number_with_client_detail_still_not_bound(self, monkeypatch):
        _patch_client(
            monkeypatch,
            detail={"title": "feat: work", "head": {"ref": "feat/x"},
                    "body": f"PR #{UNRELATED} 旧实现"},
        )
        assert resolve_pr_issue_id(_payload(), api_token="tok", repo_key=REPO) == ""

    def test_env_is_explicitly_marked_missing(self):
        evt = {"type": "pull_request_opened", "issue_id": "",
               "payload": _payload(body=f"PR #{UNRELATED} 已关闭")}
        env = {}
        _inject_issue_pr_env(env, evt, REPO)
        assert env.get("ISSUE_NUMBER") == ""
        assert env.get("ISSUE_NUMBER_MISSING") == "1"
        assert env.get("ISSUE_LINKED") == "0"
        assert env.get("ISSUE_LINK_MISSING_REASON") == "missing_related_issue"


class TestStructuredLinks:
    def test_inner_issue_nums_wins_over_body_text(self):
        payload = _payload(body=f"PR #{UNRELATED} 是背景")
        payload["object_attributes"]["inner_issue_nums"] = "owner/repo#7267"
        assert resolve_pr_issue_id(payload) == "#7267"

    def test_linked_issues_list_binds(self):
        payload = _payload(body=f"PR #{UNRELATED} 是背景")
        payload["pull_request"]["linked_issues"] = [{"number": 7267}]
        assert resolve_pr_issue_id(payload) == "#7267"

    def test_close_related_issue_relation_binds_when_it_carries_numbers(self):
        payload = _payload()
        payload["close_related_issue"] = [{"number": 7267}]
        assert resolve_pr_issue_id(payload) == "#7267"

    def test_close_related_issue_boolean_is_not_an_issue_number(self):
        payload = _payload()
        payload["object_attributes"]["close_related_issue"] = True
        assert resolve_pr_issue_id(payload) == ""

    def test_multiple_structured_links_fail_closed(self, caplog):
        payload = _payload(body="fixes #7267")
        payload["object_attributes"]["inner_issue_nums"] = (
            "owner/repo#7267,owner/repo#7270")
        with caplog.at_level(logging.WARNING):
            assert resolve_pr_issue_id(payload) == ""
        messages = " ".join(r.getMessage() for r in caplog.records)
        assert "reason=multiple_candidates" in messages

    def test_detail_structured_link_used_when_payload_lacks_it(self, monkeypatch):
        _patch_client(
            monkeypatch,
            detail={"title": "feat: work", "head": {"ref": "feat/x"},
                    "body": f"PR #{UNRELATED} 背景",
                    "inner_issue_nums": "owner/repo#7267"},
        )
        assert resolve_pr_issue_id(_payload(), api_token="tok", repo_key=REPO) == "#7267"

    def test_payload_issues_array_alone_is_not_structured(self):
        payload = _payload()
        payload["issues"] = [{"number": UNRELATED}]
        assert resolve_pr_issue_id(payload) == ""


class TestSameNumberSpaces:
    def test_structured_same_number_is_a_real_link(self):
        payload = _payload(branch="chore/rebuild", title="feat: 重建")
        payload["object_attributes"]["inner_issue_nums"] = "owner/repo#4090"
        assert resolve_pr_issue_id(payload) == "#4090"

    def test_unrelated_body_number_never_crosses_into_issue_space(self):
        payload = _payload(branch="chore/rebuild", title="feat: 重建",
                           body=f"PR #{UNRELATED} 背景")
        assert resolve_pr_issue_id(payload) == ""


class TestDeclarativeFallback:
    def test_fixes_ref_binds(self):
        assert resolve_pr_issue_id(_payload(body="fixes #7267")) == "#7267"

    def test_plain_hash_ref_does_not_bind(self):
        assert resolve_pr_issue_id(_payload(body="参见 #7267")) == ""

    def test_multiple_fixes_refs_fail_closed(self):
        assert resolve_pr_issue_id(_payload(body="fixes #7267, closes #7270")) == ""


class TestStructuredSignalUnion:
    """结构化信号（inner/关系/源分支）取并集，冲突即 fail-closed，不按来源短路。

    创建侧已不再把正文顺带提及的 ``#N`` 自动登记进 ``inner_issue_nums``
    （``create_pull`` 只自动采纳声明式引用，见 Issue #7267），因此 inner 与源分支
    指向不同 Issue 时，两者都是已声明的关联，无法区分谁正确 → fail-closed。
    """

    def test_inner_conflicting_with_branch_fails_closed(self, caplog):
        payload = _payload(branch="feat/issue-7267")
        payload["object_attributes"]["inner_issue_nums"] = "owner/repo#1234"
        with caplog.at_level(logging.WARNING):
            assert resolve_pr_issue_id(payload) == ""
        messages = " ".join(r.getMessage() for r in caplog.records)
        assert "reason=multiple_candidates" in messages
        assert "#1234" in messages and "#7267" in messages

    def test_body_mention_does_not_conflict_with_branch(self):
        payload = _payload(branch="feat/issue-7267", body=f"原 PR #{UNRELATED} 背景")
        assert resolve_pr_issue_id(payload) == "#7267"

    def test_inner_integer_list_is_parsed(self):
        payload = _payload()
        payload["object_attributes"]["inner_issue_nums"] = [7267]
        assert resolve_pr_issue_id(payload) == "#7267"

    def test_inner_and_branch_agree_binds(self):
        payload = _payload(branch="feat/issue-7267")
        payload["object_attributes"]["inner_issue_nums"] = "owner/repo#7267"
        assert resolve_pr_issue_id(payload) == "#7267"

    def test_branch_alone_is_a_structured_signal(self):
        assert resolve_pr_issue_id(_payload(branch="feat/issue-7267")) == "#7267"


_E2E_REPO = "gitcode:owner/repo7267"
_E2E_TOKEN = "test-bot-token-7267"


def _e2e_clean():
    with db_lock:
        c = db.cursor()
        for sql in (
            "DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:owner/repo7267%'",
            "DELETE FROM events WHERE repo_key LIKE 'gitcode:owner/repo7267%'",
            "DELETE FROM issue_state WHERE repo_key LIKE 'gitcode:owner/repo7267%'",
            "DELETE FROM issue WHERE repo_key LIKE 'gitcode:owner/repo7267%'",
            "DELETE FROM devops_agent_session WHERE repo_key LIKE 'gitcode:owner/repo7267%' OR id LIKE 'sess-7267-%'",
            "DELETE FROM devops_pipeline_scene WHERE repo_key LIKE 'gitcode:owner/repo7267%'",
            "DELETE FROM managed_repos WHERE repo_key LIKE 'gitcode:owner/repo7267%'",
            "DELETE FROM event_skipped WHERE repo_key LIKE 'gitcode:owner/repo7267%'",
            "DELETE FROM event_active_guard WHERE repo_key LIKE 'gitcode:owner/repo7267%'",
            "DELETE FROM agent_runtimes WHERE name LIKE '%7267-%'",
            "DELETE FROM runtime_credentials WHERE name LIKE '7267-%'",
        ):
            c.execute(sql)
        db.commit()


def _e2e_seed():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "webhook_id, dev_scene, bot_gitcode_token, gitcode_webhook_token, bot_username) "
            "VALUES (?, 'owner', 'repo7267', 'owner/repo7267', 0, 'default', ?, 'wt-7267', 'grape_bot')",
            (_E2E_REPO, _E2E_TOKEN))
        c.execute(
            "INSERT OR REPLACE INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active, pr_subscription_enabled, advanced_options) "
            "VALUES (?,?,?,?,1,1,?)",
            ("scene-7267", "scene-7267", _E2E_REPO,
             json.dumps([{"tag": "qa", "skill": "qa-cli", "enabled": True}]),
             json.dumps({"work_branch": "weekly-mys"})))
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status) "
            "VALUES (?,?,?, 'global', 'tester', 'active')",
            ("h7267" + uuid.uuid4().hex, "7267-cred", "7267-dev"))
        _cid = c.lastrowid
        c.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, status, last_seen_at, "
            "scope, owner_id, installed, healthy) "
            "VALUES ('opencode-7267','opencode-7267',?, 'online', datetime('now'), 'global', '', 1, 1)",
            (_cid,))
        _rid = c.lastrowid
        c.execute(
            "INSERT INTO devops_agent_session (id, repo_key, agent_type, runtime_id, status, enable, "
            "repo_gitcode_token) VALUES (?, ?, ?, ?, 'idle', 1, ?)",
            ("sess-7267-qa", _E2E_REPO, "qa", _rid, _E2E_TOKEN))
        db.commit()


def _run_pr_opened(*, description="", inner="", branch="feat/x",
                   title="feature update"):
    import src.domains.runtime.pipeline.event_pipeline as ep
    captured = []

    def _fake_enqueue(**kwargs):
        captured.append(kwargs.get("env_extra") or {})
        return "t_" + uuid.uuid4().hex[:8]

    obj = {"action": "open", "target_branch": "weekly-mys", "iid": 257,
           "title": title, "source_branch": branch, "description": description}
    if inner:
        obj["inner_issue_nums"] = inner
    raw = json.dumps({
        "object_attributes": obj,
        "project": {"path_with_namespace": "owner/repo7267"},
        "user": {"username": "human_user"},
    }).encode()
    patches = [
        patch("src.domains.runtime.engine.engine_select.pick_engine", return_value=0),
        patch("src.domains.runtime.engine.engine_select.engine_name", return_value="opencode"),
        patch("src.domains.runtime.engine.engine_select.get_scene_pool_engine_ids", return_value=""),
        patch("src.domains.runtime.pipeline.event_pipeline.is_plugin_mode", return_value=True),
        patch("src.domains.runtime.engine.service.get_execution_mode", return_value="remote"),
        patch("src.domains.runtime.engine.service.enqueue_task", side_effect=_fake_enqueue),
        patch("src.domains.runtime.engine.service.verify_skill_materializable",
              return_value=(True, "", 0)),
        patch("src.domains.mgmt.user.db.get_agent_bot_token", return_value=""),
        patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]),
        # 不做 PR 详情 API 网络兜底：本用例只验证派发口径。
        patch("src.domains.runtime.pipeline.event_pipeline._repo_token_for_linked_issue",
              return_value=""),
    ]
    from contextlib import ExitStack
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        ep.run_pipeline(raw, {"X-GitCode-Event": "Merge Request Hook"}, account="human_user")
    return captured


class TestRunPipelineDispatch:
    @pytest.fixture(autouse=True)
    def _setup(self):
        _e2e_clean()
        _e2e_seed()
        yield
        _e2e_clean()

    def test_unrelated_body_number_skips_issue_scenario(self, caplog):
        with caplog.at_level(logging.WARNING):
            envs = _run_pr_opened(description="重建说明：原 PR #4078 已关闭，参考 #4078")
        records = [r.getMessage() for r in caplog.records]
        messages = " ".join(records)
        assert "reason=missing_related_issue" in messages
        assert "issue scenario and issue workspace skipped" in messages
        assert envs, "PR 审查仍应按 PR 维度派发（issue 绑定降级不阻断）"
        for env in envs:
            assert env.get("ISSUE_NUMBER") == ""
            assert env.get("ISSUE_NUMBER_MISSING") == "1"
            assert env.get("ISSUE_LINK_MISSING_REASON") == "missing_related_issue"
            assert all(str(UNRELATED) not in str(v) for v in env.values()), \
                "正文编号不得进入任务 env（不按正文编号准备工作区）"
        with db_lock:
            c = db.cursor()
            c.execute("SELECT COUNT(*) FROM events WHERE repo_key=? AND issue_id LIKE '%4078%'",
                      (_E2E_REPO,))
            assert int(c.fetchone()[0] or 0) == 0

    def test_multiple_structured_candidates_log_multiple_reason(self, caplog):
        with caplog.at_level(logging.WARNING):
            envs = _run_pr_opened(branch="feat/issue-7267",
                                  inner="owner/repo7267#7267,owner/repo7267#9999")
        records = [r.getMessage() for r in caplog.records]
        dispatch = [m for m in records if "has no structured related Issue" in m]
        assert dispatch, records
        assert any("reason=multiple_candidates" in m for m in dispatch), dispatch
        assert envs, "PR 审查仍应按 PR 维度派发"
        for env in envs:
            assert env.get("ISSUE_LINK_MISSING_REASON") == "multiple_candidates"
