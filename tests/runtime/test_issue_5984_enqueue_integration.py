"""Issue #5984 集成回归：_enqueue_pipeline_task 的 TARGET_SCENE 注入。

覆盖 QA 复审 Required：
1. 回归门禁订阅唯一反查成功 → agent_tasks.env_extra 实际注入 TARGET_SCENE_ID/TARGET_SCENE。
2. 普通 QA 订阅零影响 → 不注入、不写 event_skipped、不做 PR 文件反查。
3. 本机 direct 认领路径 → _rebuild_evt_from_task 恢复目标场景字段并对齐注入口径。
"""
import json
import uuid
from contextlib import ExitStack
from unittest.mock import patch

import pytest

from src.domains.runtime.pipeline.event_pipeline import (
    TARGET_SCENE_UNRESOLVED_REASON,
    _inject_scene_env,
)
from src.kernel.session_manager import db, db_lock

_TEST_REPO = "gitcode:owner/repo-5984i"
_FULL_NAME = "owner/repo-5984i"
_BOT_TOKEN = "test-bot-token-5984i"


def _clean():
    with db_lock:
        c = db.cursor()
        for table in ("agent_tasks", "events", "issue_state", "issue",
                      "devops_agent_session", "devops_pipeline_scene",
                      "managed_repos", "event_skipped", "event_active_guard"):
            c.execute(f"DELETE FROM {table} WHERE repo_key LIKE ?", (_TEST_REPO + "%",))
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE '%5984i-%'")
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE '5984i-%'")
        db.commit()


def _seed_managed_repo():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "webhook_id, dev_scene, bot_gitcode_token, gitcode_webhook_token, bot_username) "
            "VALUES (?, 'owner', 'repo-5984i', ?, 0, 'default', ?, 'wt-5984i', 'grape_bot')",
            (_TEST_REPO, _FULL_NAME, _BOT_TOKEN))
        db.commit()


def _seed_scene(scene_id, nodes=None, advanced_options=None, pr_subscription_enabled=1,
                display_name=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO devops_pipeline_scene "
            "(scene_id, name, display_name, repo_key, nodes_json, is_active, "
            "pr_subscription_enabled, advanced_options) "
            "VALUES (?,?,?,?,?,1,?,?)",
            (scene_id, scene_id, display_name or scene_id, _TEST_REPO,
             json.dumps(nodes or [{"tag": "qa", "skill": "qa-cli", "enabled": True}]),
             pr_subscription_enabled, json.dumps(advanced_options or {})))
        db.commit()


def _seed_qa_session():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status) "
            "VALUES (?,?,?, 'global', 'tester', 'active')",
            ("h5984i" + uuid.uuid4().hex, "5984i-cred", "5984i-dev"))
        _cid = c.lastrowid
        c.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, status, last_seen_at, "
            "scope, owner_id, installed, healthy) "
            "VALUES ('opencode-5984i','opencode-5984i',?, 'online', datetime('now'), 'global', '', 1, 1)",
            (_cid,))
        _rid = c.lastrowid
        c.execute(
            "INSERT INTO devops_agent_session (id, repo_key, agent_type, runtime_id, status, "
            "enable, repo_gitcode_token) VALUES (?, ?, 'qa', ?, 'idle', 1, ?)",
            ("sess-5984i-qa", _TEST_REPO, _rid, _BOT_TOKEN))
        db.commit()


def _make_pr_opened_raw(actor="human_user", pr_num=5984, target_branch="mys-local"):
    return json.dumps({
        "object_attributes": {
            "action": "open",
            "target_branch": target_branch,
            "iid": pr_num,
            "title": "target scene integration",
        },
        "project": {"path_with_namespace": _FULL_NAME},
        "user": {"username": actor},
    }).encode()


def _run_hook(fetch_paths=None):
    """走 run_pipeline 主路由 → _enqueue_pipeline_task，捕获 enqueue_task 的 env_extra。"""
    import src.domains.runtime.pipeline.event_pipeline as ep
    captured = []

    def _fake_enqueue(**kwargs):
        captured.append(kwargs.get("env_extra") or {})
        return "t_" + uuid.uuid4().hex[:8]

    fetch_calls = []

    def _fake_fetch(repo_key, evt):
        fetch_calls.append((repo_key, evt))
        return list(fetch_paths or [])

    _patches = [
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
        patch("src.domains.runtime.pipeline.event_pipeline.resolve_pr_issue_id", return_value=""),
        patch("src.domains.runtime.pipeline.event_pipeline._evaluate_skill_scope",
              return_value={"ok": True, "source": "scene", "reason": "", "actual_scope": "repo"}),
        patch("src.domains.runtime.pipeline.event_pipeline._fetch_pr_changed_paths",
              side_effect=_fake_fetch),
    ]
    with ExitStack() as stack:
        for p in _patches:
            stack.enter_context(p)
        ep.run_pipeline(_make_pr_opened_raw(), {"X-GitCode-Event": "Merge Request Hook"},
                        account=_FULL_NAME)
    return captured, fetch_calls


def _skipped(reason=None):
    with db_lock:
        c = db.cursor()
        if reason:
            return c.execute(
                "SELECT reason, detail FROM event_skipped WHERE repo_key=? AND reason=?",
                (_TEST_REPO, reason)).fetchall()
        return c.execute(
            "SELECT reason, detail FROM event_skipped WHERE repo_key=?", (_TEST_REPO,)).fetchall()


class TestEnqueueTargetSceneIntegration:
    @pytest.fixture(autouse=True)
    def _setup(self):
        _clean()
        _seed_managed_repo()
        _seed_qa_session()
        yield
        _clean()

    def test_gate_subscription_injects_target_scene_env(self):
        _seed_scene("gate-sub", nodes=[{"tag": "qa", "skill": "scene-regression-gate-cli",
                                        "enabled": True}],
                    advanced_options={"work_branch": "mys-local"})
        _seed_scene("target-A", nodes=[{"tag": "qa", "skill": "changed-skill", "enabled": True}],
                    pr_subscription_enabled=0)

        envs, fetch_calls = _run_hook(fetch_paths=["skills/qa/changed-skill/SKILL.md"])

        assert envs, "应产生 qa 任务（PR 订阅派发）"
        assert fetch_calls, "要求目标场景的订阅应反查 PR 变更文件"
        env = envs[0]
        assert env.get("GRAPE_SCENE_ID") == "gate-sub"
        assert env.get("TARGET_SCENE_ID") == "target-A"
        assert env.get("TARGET_SCENE") == "target-A"
        assert _skipped(TARGET_SCENE_UNRESOLVED_REASON) == []

    def test_ordinary_subscription_zero_impact(self):
        _seed_scene("normal-sub", nodes=[{"tag": "qa", "skill": "qa-cli", "enabled": True}],
                    advanced_options={"work_branch": "mys-local"})
        _seed_scene("target-A", nodes=[{"tag": "qa", "skill": "changed-skill", "enabled": True}],
                    pr_subscription_enabled=0)

        envs, fetch_calls = _run_hook(fetch_paths=["skills/qa/changed-skill/SKILL.md"])

        assert envs, "普通 PR 订阅仍应正常派发"
        env = envs[0]
        assert env.get("GRAPE_SCENE_ID") == "normal-sub"
        assert "TARGET_SCENE_ID" not in env
        assert "TARGET_SCENE" not in env
        assert fetch_calls == [], "普通订阅不得触发 PR 变更文件反查"
        assert _skipped() == [], "普通订阅不得写 event_skipped"


class TestDirectClaimTargetScene:
    def test_rebuild_evt_restores_target_scene_from_task_env(self):
        from src.domains.runtime.engine.local_claimer import _rebuild_evt_from_task

        task = {
            "repo_key": _TEST_REPO,
            "issue_id": "#pr_5984_gate-sub",
            "event_type": "a2a_event",
            "event_seq": 0,
            "env_extra": {
                "GRAPE_SCENE_ID": "gate-sub",
                "TARGET_SCENE_ID": "target-A",
                "TARGET_SCENE": "target-A",
            },
        }
        evt = _rebuild_evt_from_task(task)

        assert evt["_pr_sub_scene_id"] == "gate-sub"
        assert evt["_pr_target_scene_id"] == "target-A"
        assert evt["_pr_target_scene_name"] == "target-A"
        assert evt["_pr_target_scene_resolved"] is True

        env = {}
        _inject_scene_env(
            env, _TEST_REPO, evt.get("issue_id", ""), "qa",
            scene_id_override=evt.get("_pr_sub_scene_id", ""),
            target_scene_id=evt.get("_pr_target_scene_id", ""),
            target_scene_name=evt.get("_pr_target_scene_name", ""))
        assert env.get("TARGET_SCENE_ID") == "target-A"
        assert env.get("TARGET_SCENE") == "target-A"

    def test_rebuild_evt_no_target_for_ordinary_task(self):
        from src.domains.runtime.engine.local_claimer import _rebuild_evt_from_task

        task = {
            "repo_key": _TEST_REPO,
            "issue_id": "#123",
            "event_type": "issue_opened",
            "event_seq": 0,
            "env_extra": {"GRAPE_SCENE_ID": "normal-sub"},
        }
        evt = _rebuild_evt_from_task(task)

        assert "_pr_sub_scene_id" not in evt
        assert "_pr_target_scene_id" not in evt