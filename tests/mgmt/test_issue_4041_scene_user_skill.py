# -*- coding: utf-8 -*-
"""Issue #4041：repo 级场景允许显式绑定 user 档技能（仅显式 skill_id 放行）。

覆盖：
  - ``scene_skill_scope.evaluate``：显式有效 skill_id + scope=user 放行；
    按名解析仍拒绝 user（不隐式落到个人档），返回 rebind_candidates；
  - detail 投影：resolvable=True + skill_scope/skill_owner/is_user_skill 可见；
  - 派发门禁 ``_evaluate_skill_scope`` 对显式 user skill_id 放行；
  - 跨仓复制/市场应用：``_strip_personal_skills`` 剥离为 skill_pending。
"""
import json
import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest  # noqa: E402

from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.mgmt.pipeline_config import (  # noqa: E402
    create_custom_scene, invalidate_scene_cache)


def _unique():
    return uuid.uuid4().hex[:10]


def _repo_key():
    return f"gitcode:o4041-{_unique()}/r-{_unique()}"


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


def _cleanup(repo_key, scene_id):
    with db_lock:
        db.cursor().execute(
            "DELETE FROM devops_pipeline_scene WHERE scene_id=? AND repo_key=?",
            (scene_id, repo_key))
        db.commit()
    invalidate_scene_cache(scene_id, repo_key)


class TestExplicitUserSkill:
    def test_explicit_user_skill_id_allowed_with_projection(self):
        from src.api.scene_skill_scope import evaluate
        repo = _repo_key()
        s = f"usk4041_{_unique()}"
        try:
            sid = _mk_skill("user", "42", s)
            ev = evaluate({"id": "issue", "tag": "issue", "skill": s,
                           "skill_id": sid}, repo, "repo")
            assert ev["ok"] is True
            assert ev["source"] == "skill_id"
            assert ev["skill_scope"] == "user"
            assert ev["owner"] == "42"
            assert ev["is_user_skill"] is True
        finally:
            _rm_skill(s)

    def test_name_only_user_skill_still_rejected(self):
        from src.api.scene_skill_scope import evaluate
        repo = _repo_key()
        s = f"usk4041_{_unique()}"
        try:
            _mk_skill("user", "42", s)
            ev = evaluate({"id": "issue", "tag": "issue", "skill": s},
                          repo, "repo")
            assert ev["ok"] is False
            assert ev["is_user_skill"] is True
            assert ev["source"] == "name"
            assert ev["rebind_candidates"] is not None
        finally:
            _rm_skill(s)

    def test_dispatch_gate_allows_explicit_user_skill(self):
        from src.domains.runtime.pipeline.event_pipeline import _evaluate_skill_scope
        repo = _repo_key()
        s = f"usk4041_{_unique()}"
        try:
            sid = _mk_skill("user", "42", s)
            ev = _evaluate_skill_scope(s, repo, skill_id=sid, scene_id="sc-x")
            assert ev["ok"] is True
            assert ev["actual_scope"] == "user"
        finally:
            _rm_skill(s)


class TestSceneDetailProjection:
    def test_detail_exposes_user_skill_badge_fields(self):
        from src.domains.mgmt.routes.scenes import get_scene_detail
        repo = _repo_key()
        scene_id = f"sc-{_unique()}"
        s = f"usk4041_{_unique()}"
        try:
            sid = _mk_skill("user", "42", s)
            create_custom_scene(
                scene_id=scene_id, name=f"scene-{scene_id}", description="d",
                repo_key=repo,
                nodes=[{"id": "issue", "tag": "issue", "skill": s,
                        "skill_id": sid, "enabled": True}])
            detail = get_scene_detail(
                scene_id, repo=repo.split(":", 1)[-1],
                user={"username": "alice", "id": 1})
            node = detail["nodes"][0]
            assert node["resolvable"] is True
            assert node["skill_scope"] == "user"
            assert node["skill_owner"] == "42"
            assert node["is_user_skill"] is True
            assert node["scope_check"]["skill_scope"] == "user"
            assert node["scope_check"]["owner"] == "42"
            assert node["scope_check"]["is_user_skill"] is True
        finally:
            _cleanup(repo, scene_id)
            _rm_skill(s)


class TestStripPersonalSkills:
    def test_strip_explicit_user_skill_to_pending(self):
        from src.domains.mgmt.routes.scenes import _strip_personal_skills
        repo = _repo_key()
        s = f"usk4041_{_unique()}"
        try:
            sid = _mk_skill("user", "42", s)
            nodes = [{"id": "issue", "tag": "issue", "skill": s,
                      "skill_id": sid, "enabled": True}]
            stripped = _strip_personal_skills(nodes, repo, "copy:test")
            assert stripped == [{"node_id": "issue", "skill": s, "owner": "42"}]
            assert nodes[0]["skill_pending"] == s
            assert nodes[0]["skill"] == ""
            assert int(nodes[0]["skill_id"]) == 0
        finally:
            _rm_skill(s)

    def test_does_not_strip_repo_or_official(self):
        from src.domains.mgmt.routes.scenes import _strip_personal_skills
        repo = _repo_key()
        s_repo = f"rsk4041_{_unique()}"
        s_off = f"osk4041_{_unique()}"
        try:
            sid = _mk_skill("repo", repo, s_repo)
            oid = _mk_skill("official", "", s_off)
            nodes = [
                {"id": "issue", "tag": "issue", "skill": s_repo,
                 "skill_id": sid, "enabled": True},
                {"id": "qa", "tag": "qa", "skill": s_off,
                 "skill_id": oid, "enabled": True},
            ]
            assert _strip_personal_skills(nodes, repo, "copy:test") == []
            assert nodes[0]["skill"] == s_repo
            assert nodes[1]["skill"] == s_off
        finally:
            _rm_skill(s_repo)
            _rm_skill(s_off)

    def test_db_error_strips_fail_closed(self, monkeypatch):
        """DB 查询异常无法证明不是 user 档 → fail-closed 仍剥离，避免跨仓泄漏。"""
        from src.domains.mgmt.routes import scenes as scenes_mod
        s = f"usk4041_{_unique()}"
        nodes = [{"id": "issue", "tag": "issue", "skill": s,
                  "skill_id": 987654, "enabled": True}]

        def _boom(*args, **kwargs):
            raise RuntimeError("db down")

        import src.domains.mgmt.user.db as user_db
        monkeypatch.setattr(user_db, "get_skill_by_id", _boom)
        monkeypatch.setattr(user_db, "get_skill_scope_info", _boom)
        stripped = scenes_mod._strip_personal_skills(nodes, _repo_key(), "copy:test")
        assert stripped == [{"node_id": "issue", "skill": s, "owner": ""}]
        assert nodes[0]["skill_pending"] == s
        assert nodes[0]["skill"] == ""
        assert int(nodes[0]["skill_id"]) == 0


class TestCopySceneStripsPersonalSkill:
    def test_copy_personal_skill_becomes_pending(self, monkeypatch):
        from src.domains.mgmt.routes.scenes import copy_scene
        import src.domains.mgmt.pipeline_config as pc
        repo = _repo_key()
        scene_id = f"sc-{_unique()}"
        s = f"usk4041_{_unique()}"
        captured = {}

        def _fake_create(**kw):
            captured.update(kw)
            return 1

        try:
            sid = _mk_skill("user", "42", s)
            create_custom_scene(
                scene_id=scene_id, name=f"scene-{scene_id}", description="d",
                repo_key=repo, created_by="alice",
                nodes=[{"id": "issue", "tag": "issue", "skill": s,
                        "skill_id": sid, "enabled": True}])
            monkeypatch.setattr(pc, "create_custom_scene", _fake_create)
            resp = copy_scene(
                scene_id, body=None,
                user={"username": "alice", "id": 1, "org_id": 0,
                       "auth_type": "session_token"},
                repo=repo.split(":", 1)[-1])
            assert resp["cleared_skills"] == [
                {"node_id": "issue", "skill": s, "owner": "42"}]
            node = captured["nodes"][0]
            assert node["skill_pending"] == s
            assert node["skill"] == ""
            assert int(node.get("skill_id") or 0) == 0
        finally:
            _cleanup(repo, scene_id)
            _rm_skill(s)

class TestExperienceReceipt:
    def test_experience_returns_cleared_skills(self):
        import inspect
        from src.domains.mgmt.routes import scenes as scenes_mod
        src = inspect.getsource(scenes_mod.experience_market_scene)
        assert "_strip_personal_skills(" in src
        assert '"cleared_skills": _stripped_personal' in src


class TestSceneSkillUserBindingAudit:
    """QA C3（#4040/#4041 复审）：保存写入 user 档显式绑定必须落审计留痕。"""

    def _count_audit(self, scene_id):
        with db_lock:
            row = db.cursor().execute(
                "SELECT COUNT(*) FROM audit_logs WHERE event_type='scene_skill_user_binding' "
                "AND detail LIKE ?", (f"%{scene_id}%",)).fetchone()
        return int(row[0] or 0)

    def test_create_scene_with_user_binding_writes_audit(self):
        from src.domains.mgmt.routes.scenes import _audit_scene_user_skill_bindings
        repo = _repo_key()
        s = f"uskaudit_{_unique()}"
        scene_id = f"scaudit_{_unique()}"
        try:
            sid = _mk_skill("user", "42", s)
            nodes = [{"id": "issue", "tag": "issue", "skill": s,
                      "skill_id": sid, "enabled": True}]
            _audit_scene_user_skill_bindings(
                nodes, repo, scene_id, {"id": 7, "username": "tester7"})
            assert self._count_audit(scene_id) == 1, (
                "显式绑定 user 档技能必须写 scene_skill_user_binding 审计行（QA C3）")
        finally:
            with db_lock:
                db.cursor().execute(
                    "DELETE FROM audit_logs WHERE event_type='scene_skill_user_binding'")
                db.commit()
            _rm_skill(s)

    def test_create_scene_repo_scope_skill_no_audit(self):
        from src.domains.mgmt.routes.scenes import _audit_scene_user_skill_bindings
        repo = _repo_key()
        s = f"uskauditr_{_unique()}"
        scene_id = f"scauditr_{_unique()}"
        try:
            sid = _mk_skill("repo", "42", s)
            nodes = [{"id": "issue", "tag": "issue", "skill": s,
                      "skill_id": sid, "enabled": True}]
            _audit_scene_user_skill_bindings(
                nodes, repo, scene_id, {"id": 7, "username": "tester7"})
            assert self._count_audit(scene_id) == 0, (
                "repo/official 档绑定不产生 user 绑定审计行")
        finally:
            with db_lock:
                db.cursor().execute(
                    "DELETE FROM audit_logs WHERE event_type='scene_skill_user_binding'")
                db.commit()
            _rm_skill(s)

    def _audit_rows(self, scene_id):
        with db_lock:
            return db.cursor().execute(
                "SELECT ip, detail FROM audit_logs "
                "WHERE event_type='scene_skill_user_binding' AND detail LIKE ?",
                (f"%{scene_id}%",)).fetchall()

    def _clear_audit(self):
        with db_lock:
            db.cursor().execute(
                "DELETE FROM audit_logs WHERE event_type='scene_skill_user_binding'")
            db.commit()

    def test_audit_ip_populated_when_request_given(self):
        """架构守护 C3（第2轮）：带 request 的仓库级写入审计 ip 非空。"""
        from src.domains.mgmt.routes.scenes import _audit_scene_user_skill_bindings
        repo = _repo_key()
        s = f"uskaip_{_unique()}"
        scene_id = f"scaip_{_unique()}"

        class _Client:
            host = "203.0.113.7"  # TEST-NET-3 文档保留段（合规 §1.1-1-5：不可用私网段示例 IP）

        class _Req:
            client = _Client()

        try:
            sid = _mk_skill("user", "42", s)
            nodes = [{"id": "issue", "tag": "issue", "skill": s,
                      "skill_id": sid, "enabled": True}]
            _audit_scene_user_skill_bindings(
                nodes, repo, scene_id, {"id": 7, "username": "tester7"}, _Req())
            rows = self._audit_rows(scene_id)
            assert len(rows) == 1, "显式 user 绑定必须写审计行"
            assert (rows[0][0] or "").strip(), (
                "带 request 的仓库级写入审计 ip 必须非空（QA C3 第二轮）")
        finally:
            self._clear_audit()
            _rm_skill(s)

    def test_market_create_user_binding_writes_audit(self):
        """架构守护 C3（第2轮）：市场模板保存显式 user 绑定必须留审计痕。"""
        from src.domains.mgmt.routes.scenes import (create_market_scene,
                                                    CreateMarketSceneRequest)
        owner, repo = f"o4041a{_unique()}", f"r4041a{_unique()}"
        s = f"uskamkt_{_unique()}"
        market_id = None
        try:
            sid = _mk_skill("user", "42", s)
            body = CreateMarketSceneRequest(
                name=f"m-audit-{_unique()}",
                nodes=[{"id": "issue", "tag": "issue", "skill": s,
                        "skill_id": sid, "enabled": True}])
            resp = create_market_scene(
                body, user={"username": "me", "id": 7}, repo=f"{owner}/{repo}")
            market_id = resp["id"]
            rows = self._audit_rows(f"market:{market_id}")
            assert len(rows) == 1, (
                "市场模板显式 user 绑定必须写 scene_skill_user_binding 审计行（QA C3 第二轮）")
            detail = json.loads(rows[0][1])
            assert detail.get("skill_id") == sid
            assert "owner" in detail and "node_tag" in detail
            assert detail.get("operator") == "me"
        finally:
            self._clear_audit()
            if market_id:
                with db_lock:
                    db.cursor().execute(
                        "DELETE FROM scene_market WHERE id=?", (market_id,))
                    db.commit()
            _rm_skill(s)

    def test_market_update_user_binding_writes_audit(self):
        """架构守护 C3（第2轮）：市场模板更新显式 user 绑定同样必须留审计痕。"""
        from src.domains.mgmt.routes.scenes import (update_market_scene,
                                                     UpdateMarketSceneRequest)
        from src.domains.mgmt.user.db import create_scene_market
        repo = _repo_key()
        s = f"uskamktu_{_unique()}"
        market_id = None
        try:
            market_id = create_scene_market(
                name=f"m-audit-u-{_unique()}", display_name="t", description="d",
                scope="repo", repo_key=repo, source_user_id=7,
                nodes_json=json.dumps(
                    [{"id": "issue", "tag": "issue", "skill": "issue-cli",
                      "enabled": True}], ensure_ascii=False))
            sid = _mk_skill("user", "42", s)
            body = UpdateMarketSceneRequest(
                nodes=[{"id": "issue", "tag": "issue", "skill": s,
                        "skill_id": sid, "enabled": True}])
            update_market_scene(
                market_id, body, user={"username": "me", "id": 7})
            rows = self._audit_rows(f"market:{market_id}")
            assert len(rows) == 1, (
                "市场模板更新显式 user 绑定必须写 scene_skill_user_binding 审计行")
            detail = json.loads(rows[0][1])
            assert detail.get("skill_id") == sid
        finally:
            self._clear_audit()
            if market_id:
                with db_lock:
                    db.cursor().execute(
                        "DELETE FROM scene_market WHERE id=?", (market_id,))
                    db.commit()
            _rm_skill(s)


class TestExplicitBindingSurvivesMigrationReplay:
    """C4 复核：#4041 显式绑定 + 迁移 202611260018 重放共存（未盖章库/恢复库场景）。"""

    def test_valid_explicit_binding_kept_through_repair_and_postcheck(self):
        from src.domains.mgmt.migrations.scene_skill_pending_repair import (
            repair_scene_user_skill_ids, verify_scene_skill_pending)
        repo = _repo_key()
        s = f"uskmig_{_unique()}"
        scene_id = f"scmig_{_unique()}"
        try:
            sid = _mk_skill("user", "42", s)
            with db_lock:
                db.cursor().execute(
                    "INSERT INTO devops_pipeline_scene "
                    "(scene_id, name, repo_key, nodes_json, is_active, created_at, updated_at) "
                    "VALUES (?,?,?,?,1,'now','now')",
                    (scene_id, scene_id, repo, json.dumps([
                        {"id": "issue", "tag": "issue", "skill": s,
                         "skill_id": sid, "enabled": True}])))
                db.commit()
            report = repair_scene_user_skill_ids()
            with db_lock:
                row = db.cursor().execute(
                    "SELECT nodes_json FROM devops_pipeline_scene WHERE scene_id=?",
                    (scene_id,)).fetchone()
            node = json.loads(row[0])[0]
            assert node.get("skill_id") == sid, (
                "修复迁移重放必须保留有效 user 档显式绑定（#4041 主人拍板口径）")
            assert not node.get("skill_pending")
            # post_check 已降为告警：显式绑定在场不再 raise
            verify_scene_skill_pending()
        finally:
            with db_lock:
                db.cursor().execute(
                    "DELETE FROM devops_pipeline_scene WHERE scene_id=?", (scene_id,))
                db.commit()
            _rm_skill(s)

    def test_dangling_user_id_cleared_through_replay(self):
        from src.domains.mgmt.migrations.scene_skill_pending_repair import (
            repair_scene_user_skill_ids)
        repo = _repo_key()
        scene_id = f"scmigd_{_unique()}"
        try:
            with db_lock:
                db.cursor().execute(
                    "INSERT INTO devops_pipeline_scene "
                    "(scene_id, name, repo_key, nodes_json, is_active, created_at, updated_at) "
                    "VALUES (?,?,?,?,1,'now','now')",
                    (scene_id, scene_id, repo, json.dumps([
                        {"id": "issue", "tag": "issue", "skill": f"gone_{_unique()}",
                         "skill_id": 999999999, "enabled": True}])))
                db.commit()
            repair_scene_user_skill_ids()
            with db_lock:
                row = db.cursor().execute(
                    "SELECT nodes_json FROM devops_pipeline_scene WHERE scene_id=?",
                    (scene_id,)).fetchone()
            node = json.loads(row[0])[0]
            assert not node.get("skill_id"), "悬空 id 仍须被清（修复迁移职责不变）"
        finally:
            with db_lock:
                db.cursor().execute(
                    "DELETE FROM devops_pipeline_scene WHERE scene_id=?", (scene_id,))
                db.commit()
