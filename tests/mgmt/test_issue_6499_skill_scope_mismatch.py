# -*- coding: utf-8 -*-
"""Issue #6499：repo 级场景引用 user 级技能的保存/体检/派发三侧治本。

覆盖：
  R1 共享判官：根因 scope_mismatch + 一键复制修复路径（convert 接口）；
  R2 建单预检：skill_unresolvable 细分 root_cause=scope_mismatch + repair_paths；
  R3 存量体检 + 批量修复（unbind / dry_run 不写库）；
  R4 派发侧可配置降级策略与一次性告警去重；
  R5 个人技能复制为仓库技能接口幂等分支。
"""
import json
import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from src.kernel.session_manager import db, db_lock  # noqa: E402

_MISSING = object()


def _unique():
    return uuid.uuid4().hex[:10]


def _repo_parts():
    return f"o6499-{_unique()}", f"r-{_unique()}"


def _mk_skill(scope="user", owner="", sname="", agent_type="issue"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO skill (skill_name, display_name, description, agent_type, "
            "skill_path, file_path, scope, owner_id, is_active) "
            "VALUES (?,?,?,?,?,?,?,?,1)",
            (sname, sname, "desc", agent_type, sname, "", scope, owner))
        db.commit()
        return c.lastrowid


def _rm_skill(sname):
    with db_lock:
        db.cursor().execute("DELETE FROM skill WHERE skill_name=?", (sname,))
        db.commit()


def _cleanup_scene(repo_key, scene_id):
    from src.domains.mgmt.pipeline_config import invalidate_scene_cache
    with db_lock:
        db.cursor().execute(
            "DELETE FROM devops_pipeline_scene WHERE scene_id=? AND repo_key=?",
            (scene_id, repo_key))
        db.commit()
    invalidate_scene_cache(scene_id, repo_key)


def _create_scene(repo_key, scene_id, nodes):
    from src.domains.mgmt.pipeline_config import create_custom_scene
    create_custom_scene(
        scene_id=scene_id, name=f"scene-{scene_id}", description="issue 6499",
        repo_key=repo_key, nodes=nodes)


class TestSharedJudge:
    """R1：共享判官给出根因与一键修复路径。"""

    def test_mismatch_points_to_convert_endpoint(self):
        from src.api.scene_skill_scope import evaluate, repair_paths
        owner, repo = _repo_parts()
        repo_key = f"gitcode:{owner}/{repo}"
        sname = f"usk6499_{_unique()}"
        try:
            _mk_skill("user", "42", sname)
            res = evaluate({"id": "issue", "tag": "issue", "skill": sname}, repo_key, "repo")
            assert res["ok"] is False
            assert res["repo_key"] == repo_key
            paths = repair_paths(res)
            assert any("/copy-to-repo" in p and str(res["skill_id"]) in p for p in paths)
        finally:
            _rm_skill(sname)


class TestScenePrecheck:
    """R2：建单预检把不可解析细分出 scope_mismatch 根因。"""

    def _patch(self, monkeypatch, nodes):
        import src.domains.mgmt.pipeline_config as pc
        cfg = {"scene_id": "scene_6499", "name": "s", "nodes": nodes}
        monkeypatch.setattr(pc, "get_pipeline_config",
                            lambda scene_id, repo_key="", use_cache=True: cfg)

    def test_scope_mismatch_has_root_cause_and_repair(self, monkeypatch):
        from src.domains.runtime import scene_precheck
        owner, repo = _repo_parts()
        sname = f"usk6499_{_unique()}"
        try:
            _mk_skill("user", "42", sname)
            self._patch(monkeypatch, [
                {"id": "coding", "tag": "coding", "skill": sname, "enabled": True,
                 "next": "done"}])
            out = scene_precheck.precheck_scene(
                "scene_6499", f"gitcode:{owner}/{repo}", {"username": "me", "id": ""})
            assert out["ok"] is False
            p = next(p for p in out["problems"] if p["reason_code"] == "skill_unresolvable")
            assert p.get("root_cause") == "scope_mismatch"
            assert p.get("repair_paths")
        finally:
            _rm_skill(sname)


class TestAuditAndRepair:
    """R3：存量体检告警清单 + 批量解绑修复。"""

    def test_audit_then_repair_unbinds(self, monkeypatch):
        import src.domains.mgmt.routes.skills as skills
        from src.domains.mgmt.routes.scenes import (
            audit_scene_skill_scope, repair_scene_skill_scope)
        owner, repo = _repo_parts()
        repo_key = f"gitcode:{owner}/{repo}"
        repo_display = f"{owner}/{repo}"
        scene_id = f"sc-{_unique()}"
        sname = f"usk6499_{_unique()}"
        user = {"username": "me", "id": 7}
        # 修复端点要求调用者托管该仓库（require_no_session_token 之外的成员校验）。
        monkeypatch.setattr(skills, "_user_repo_keys",
                            lambda u: {"gitcode:" + repo_display})
        try:
            _mk_skill("user", "42", sname)
            _create_scene(repo_key, scene_id, [
                {"id": "issue", "tag": "issue", "skill": sname, "skill_id": 0,
                 "enabled": True, "next": "done"}])
            audit = audit_scene_skill_scope(repo=repo_display, limit=200, user=user)
            assert audit["total_conflicts"] == 1
            v = audit["violations"][0]
            assert v["root_cause"] == "scope_mismatch"
            assert v["repair_paths"]
            assert v["scene_id"] == scene_id

            # dry_run 只出计划，不写库
            plan = repair_scene_skill_scope(
                repo=repo_display, mode="unbind", limit=200, dry_run=True, user=user)
            assert plan["dry_run"] is True
            assert plan["total_actions"] >= 1
            assert audit_scene_skill_scope(
                repo=repo_display, limit=200, user=user)["total_conflicts"] == 1

            done = repair_scene_skill_scope(
                repo=repo_display, mode="unbind", limit=200, dry_run=False, user=user)
            assert done["repaired_scenes"] >= 1
            assert audit_scene_skill_scope(
                repo=repo_display, limit=200, user=user)["total_conflicts"] == 0
        finally:
            _cleanup_scene(repo_key, scene_id)
            _rm_skill(sname)

    def test_copy_failure_does_not_unbind(self, monkeypatch):
        import src.domains.mgmt.routes.skills as skills
        from src.domains.mgmt.routes.scenes import repair_scene_skill_scope
        owner, repo = _repo_parts()
        repo_key = f"gitcode:{owner}/{repo}"
        repo_display = f"{owner}/{repo}"
        scene_id = f"sc-{_unique()}"
        sname = f"usk6499_{_unique()}"
        user = {"username": "me", "id": 7}
        monkeypatch.setattr(skills, "_user_repo_keys",
                            lambda u: {"gitcode:" + repo_display})

        def _boom(*a, **k):
            raise HTTPException(status_code=502, detail={"message": "obs down"})

        monkeypatch.setattr(skills, "copy_skill_to_repo", _boom)
        try:
            _mk_skill("user", "42", sname)
            _create_scene(repo_key, scene_id, [
                {"id": "issue", "tag": "issue", "skill": sname, "skill_id": 0,
                 "enabled": True, "next": "done"}])
            out = repair_scene_skill_scope(
                repo=repo_display, mode="copy", limit=200, dry_run=False, user=user)
            assert out["total_actions"] >= 1
            assert any(a["action"] == "copy_failed" for a in out["scenes"][0]["actions"])
            with db_lock:
                c = db.cursor()
                c.execute(
                    "SELECT nodes_json FROM devops_pipeline_scene WHERE scene_id=? AND repo_key=?",
                    (scene_id, repo_key))
                nodes = json.loads(c.fetchone()[0])
            node = next(n for n in nodes if n.get("id") == "issue")
            # 复制失败不得回落 unbind：节点原技能引用保持。
            assert node.get("skill") == sname
            assert int(node.get("skill_id") or 0) == 0
        finally:
            _cleanup_scene(repo_key, scene_id)
            _rm_skill(sname)


class TestDispatchDegrade:
    """R4：派发侧可配置降级 + 一次性告警去重。"""

    def test_policy_defaults_to_deny(self, monkeypatch):
        monkeypatch.delenv("GRAPE_SKILL_SCOPE_ON_MISMATCH", raising=False)
        from src.api.scene_skill_scope import (
            scope_mismatch_policy, should_degrade_skill_scope_mismatch)
        assert scope_mismatch_policy() == "deny"
        assert should_degrade_skill_scope_mismatch({"source": "name"}) is False

    def test_warn_degrades_only_scope_mismatch(self, monkeypatch):
        monkeypatch.setenv("GRAPE_SKILL_SCOPE_ON_MISMATCH", "warn")
        from src.api.scene_skill_scope import should_degrade_skill_scope_mismatch
        assert should_degrade_skill_scope_mismatch(
            {"source": "name", "actual_scope": "user", "expected_scope": "repo"}) is True
        assert should_degrade_skill_scope_mismatch({"source": "db_error"}) is False

    def test_one_time_alert_dedupes(self, monkeypatch):
        from src.domains.runtime.pipeline.event_pipeline import (
            _alert_skill_scope_mismatch_once, _SKILL_SCOPE_MISMATCH_ALERTED)
        # Enable dedup for this test (default TTL=0 = disabled).
        monkeypatch.setattr(
            "src.domains.runtime.pipeline.event_pipeline._SKILL_SCOPE_MISMATCH_ALERT_TTL",
            3600)
        _SKILL_SCOPE_MISMATCH_ALERTED.clear()
        args = ("gitcode:o/r", "skill-x", "scene-x", "coding")
        res = {"actual_scope": "user", "expected_scope": "repo", "reason": "mismatch"}
        assert _alert_skill_scope_mismatch_once(*args, res) is True
        assert _alert_skill_scope_mismatch_once(*args, res) is False


class TestCopyToRepo:
    """R5：个人技能复制为仓库技能接口幂等分支。"""

    def test_existing_repo_skill_returns_idempotent(self, monkeypatch):
        import src.domains.mgmt.routes.skills as skills
        owner, repo = _repo_parts()
        repo_key = f"gitcode:{owner}/{repo}"
        sname = f"usk6499_{_unique()}"
        try:
            usid = _mk_skill("user", "7", sname)
            rsid = _mk_skill("repo", repo_key, sname)
            monkeypatch.setattr(skills, "_user_repo_keys", lambda user: {repo_key})
            monkeypatch.setattr(skills, "_resolve_convert_target",
                                lambda target, r, user: (repo_key, f"{owner}/{repo}"))
            out = skills.copy_skill_to_repo(
                usid, skills.CopySkillToRepoRequest(repo=f"{owner}/{repo}"),
                {"id": 7, "username": "me"})
            assert out["copied"] is False
            assert out["skill_id"] == rsid
        finally:
            _rm_skill(sname)