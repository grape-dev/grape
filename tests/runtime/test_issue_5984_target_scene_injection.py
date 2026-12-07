"""Issue #5984：PR 订阅派发注入 TARGET_SCENE_ID / TARGET_SCENE。

覆盖：订阅高级选项显式覆盖、PR 变更技能唯一反查、多候选 fail-closed、
普通 Issue 路径不误注入。
"""
import json

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.pipeline.event_pipeline import (
    TARGET_SCENE_UNRESOLVED_REASON,
    _inject_scene_env,
    _resolve_pr_target_scene,
)

_REPO = "gitcode:owner/repo-5984"


def _clean():
    with db_lock:
        c = db.cursor()
        for table in ("devops_pipeline_scene", "event_skipped", "events",
                      "agent_tasks", "issue_state", "issue"):
            c.execute(f"DELETE FROM {table} WHERE repo_key LIKE ?", (_REPO + "%",))
        db.commit()


def _seed_scene(scene_id, nodes=None, advanced_options=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO devops_pipeline_scene "
            "(scene_id, name, display_name, repo_key, nodes_json, is_active, "
            "pr_subscription_enabled, advanced_options) "
            "VALUES (?,?,?,?,?,1,1,?)",
            (scene_id, scene_id, scene_id, _REPO,
             json.dumps(nodes or [{"tag": "qa", "skill": "qa-cli", "enabled": True}]),
             json.dumps(advanced_options or {})),
        )
        db.commit()


def _evt(paths=None, issue_id="", event_type="pull_request_opened"):
    payload = {}
    if paths:
        payload["files"] = [{"path": p} for p in paths]
    return {"type": event_type, "event_type": event_type,
            "issue_id": issue_id, "payload": payload, "_pr_diff_files": list(paths or [])}


def _skipped(reason=None):
    with db_lock:
        c = db.cursor()
        if reason:
            rows = c.execute(
                "SELECT reason, detail FROM event_skipped WHERE repo_key=? AND reason=?",
                (_REPO, reason)).fetchall()
        else:
            rows = c.execute(
                "SELECT reason, detail FROM event_skipped WHERE repo_key=?", (_REPO,)).fetchall()
    return rows


@pytest.fixture(autouse=True)
def _setup():
    _clean()
    yield
    _clean()


def test_explicit_target_scene_override_wins_over_reverse_lookup():
    _seed_scene("gate-sub", advanced_options={
        "work_branch": "weekly-mys", "target_scene_id": "target-A"})
    _seed_scene("target-A", nodes=[{"tag": "qa", "skill": "bound-skill"}])
    _seed_scene("target-B", nodes=[{"tag": "qa", "skill": "changed-skill"}])
    evt = _evt(["skills/qa/changed-skill/SKILL.md"])

    sid, name = _resolve_pr_target_scene(
        _REPO, evt, "gate-sub", qa_skill="scene-regression-gate-cli")

    assert sid == "target-A"
    assert name == "target-A"
    assert _skipped(TARGET_SCENE_UNRESOLVED_REASON) == []


def test_unique_reverse_lookup_injects_target_scene():
    _seed_scene("gate-sub")
    _seed_scene("target-A", nodes=[{"tag": "qa", "skill": "changed-skill"}])
    evt = _evt(["skills/qa/changed-skill/SKILL.md"])

    sid, name = _resolve_pr_target_scene(
        _REPO, evt, "gate-sub", qa_skill="scene-regression-gate-cli")

    assert (sid, name) == ("target-A", "target-A")
    env = {}
    _inject_scene_env(env, _REPO, scene_id_override="gate-sub",
                      target_scene_id=sid, target_scene_name=name)
    assert env["TARGET_SCENE_ID"] == "target-A"
    assert env["TARGET_SCENE"] == "target-A"


def test_multiple_candidate_scenes_fail_closed():
    _seed_scene("gate-sub")
    _seed_scene("target-A", nodes=[{"tag": "qa", "skill": "changed-skill"}])
    _seed_scene("target-B", nodes=[{"tag": "qa", "skill": "changed-skill"}])
    evt = _evt(["skills/qa/changed-skill/SKILL.md"])

    sid, name = _resolve_pr_target_scene(
        _REPO, evt, "gate-sub", qa_skill="scene-regression-gate-cli")

    assert (sid, name) == ("", "")
    rows = _skipped(TARGET_SCENE_UNRESOLVED_REASON)
    assert len(rows) == 1
    detail = rows[0][1]
    assert "TARGET_SCENE_ID" in detail
    assert "target_scene_id" in detail
    assert "target-A" in detail and "target-B" in detail

    env = {}
    _inject_scene_env(env, _REPO, scene_id_override="gate-sub",
                      target_scene_id=sid, target_scene_name=name)
    assert "TARGET_SCENE_ID" not in env
    assert "TARGET_SCENE" not in env


def test_invalid_explicit_target_scene_fail_closed():
    _seed_scene("gate-sub", advanced_options={"target_scene_id": "does-not-exist"})
    evt = _evt(["skills/qa/anything/SKILL.md"])

    sid, name = _resolve_pr_target_scene(
        _REPO, evt, "gate-sub", qa_skill="scene-regression-gate-cli")

    assert (sid, name) == ("", "")
    assert len(_skipped(TARGET_SCENE_UNRESOLVED_REASON)) == 1


def test_ordinary_subscription_no_changed_skill_zero_impact():
    """普通 QA 订阅（未要求目标场景、无显式配置）：反查不到技能也不得留痕。"""
    _seed_scene("normal-sub")
    evt = _evt(["README.md"])

    sid, name = _resolve_pr_target_scene(
        _REPO, evt, "normal-sub", qa_skill="qa-cli")

    assert (sid, name) == ("", "")
    assert _skipped() == []


def test_ordinary_subscription_unique_lookup_zero_impact():
    """普通 QA 订阅即便能唯一反查到场景，也不得注入、不得留痕。"""
    _seed_scene("normal-sub")
    _seed_scene("target-A", nodes=[{"tag": "qa", "skill": "changed-skill"}])
    evt = _evt(["skills/qa/changed-skill/SKILL.md"])

    sid, name = _resolve_pr_target_scene(
        _REPO, evt, "normal-sub", qa_skill="qa-cli")

    assert (sid, name) == ("", "")
    assert _skipped() == []


def test_ordinary_subscription_multiple_candidates_zero_impact():
    """普通 QA 订阅多候选时不得写 target_scene_unresolved。"""
    _seed_scene("normal-sub")
    _seed_scene("target-A", nodes=[{"tag": "qa", "skill": "changed-skill"}])
    _seed_scene("target-B", nodes=[{"tag": "qa", "skill": "changed-skill"}])
    evt = _evt(["skills/qa/changed-skill/SKILL.md"])

    sid, name = _resolve_pr_target_scene(
        _REPO, evt, "normal-sub", qa_skill="qa-cli")

    assert (sid, name) == ("", "")
    assert _skipped() == []


def test_ordinary_issue_path_does_not_inject_target_scene():
    _seed_scene("issue-scene")
    env = {}
    _inject_scene_env(env, _REPO, issue_id="#123", agent_type="coding")

    assert env["GRAPE_SCENE_ID"] == ""
    assert "TARGET_SCENE_ID" not in env
    assert "TARGET_SCENE" not in env
    assert _skipped() == []
