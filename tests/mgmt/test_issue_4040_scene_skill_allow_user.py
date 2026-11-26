# -*- coding: utf-8 -*-
"""Issue #4040：场景技能解析单一化（按名禁个人档 + 显式 id 权威 + 存量回填修复）。

覆盖：
  R1 resolve_skill_id / resolve_skill_dispatch 的 allow_user 开关（默认 True 保持
     #367；False 只认 repo→official）；
  R2 4 条名字通道（apply_scene 落 session / 市场模板应用 / Autopilot 入队预解析 /
     派发名字降级）显式传 allow_user=False；
  R3 幂等 migration：user 档 skill_id → 同名 repo/official 改写；否则清 id +
     skill_pending；连跑两次结果一致；
  R4 #979 backfill 改为 allow_user=False，不再自动回填个人档。
"""
import json
import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest  # noqa: E402

from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.mgmt.user import db as udb  # noqa: E402


def _unique():
    return uuid.uuid4().hex[:10]


def _repo_key():
    return f"gitcode:o4040-{_unique()}/r-{_unique()}"


def _mk_skill(scope="repo", owner="", sname="", agent_type="issue"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO skill (skill_name, display_name, description, agent_type, "
            "skill_path, file_path, scope, owner_id, is_active) "
            "VALUES (?,?,?,?,?,?,?,?,1)",
            (sname, sname, "desc", agent_type, sname, "", scope, owner))
        db.commit()
        return c.lastrowid


def _rm_skills(*names):
    with db_lock:
        for n in names:
            db.cursor().execute("DELETE FROM skill WHERE skill_name=?", (n,))
        db.commit()


def _insert_scene(scene_id, repo_key, nodes):
    with db_lock:
        db.cursor().execute(
            "INSERT INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active, created_at, updated_at) "
            "VALUES (?,?,?,?,1,'now','now')",
            (scene_id, scene_id, repo_key, json.dumps(nodes)))
        db.commit()


def _scene_nodes(scene_id):
    with db_lock:
        row = db.cursor().execute(
            "SELECT nodes_json FROM devops_pipeline_scene WHERE scene_id=?",
            (scene_id,)).fetchone()
    return json.loads(row[0]) if row else None


def _cleanup_scene(repo_key, scene_id):
    with db_lock:
        db.cursor().execute(
            "DELETE FROM devops_pipeline_scene WHERE scene_id=? AND repo_key=?",
            (scene_id, repo_key))
        db.commit()
    from src.api.pipeline_config import invalidate_scene_cache
    invalidate_scene_cache(scene_id, repo_key)


class TestAllowUserSwitch:
    """R1：allow_user 默认保持 #367，False 只认 repo→official。"""

    def test_default_user_priority_preserved(self):
        repo_key = _repo_key()
        sname = f"au4040_{_unique()}"
        try:
            sid_u = _mk_skill("user", "424242", sname)
            sid_o = _mk_skill("official", "", sname)
            assert udb.resolve_skill_id(sname, repo_key=repo_key,
                                        user_id="424242") == sid_u
            assert udb.resolve_skill_id(sname, repo_key=repo_key,
                                        user_id="424242", allow_user=True) == sid_u
            assert udb.resolve_skill_id(sname, repo_key=repo_key) == sid_o
        finally:
            _rm_skills(sname)

    def test_allow_user_false_prefers_repo(self):
        repo_key = _repo_key()
        sname = f"au4040r_{_unique()}"
        try:
            sid_repo = _mk_skill("repo", repo_key, sname)
            _mk_skill("user", "424242", sname)
            got = udb.resolve_skill_id(sname, repo_key=repo_key,
                                       user_id="424242", allow_user=False)
            assert got == sid_repo
        finally:
            _rm_skills(sname)

    def test_allow_user_false_user_only_returns_zero(self):
        repo_key = _repo_key()
        sname = f"au4040u_{_unique()}"
        try:
            _mk_skill("user", "424242", sname)
            assert udb.resolve_skill_id(sname, repo_key=repo_key,
                                        user_id="424242", allow_user=False) == 0
        finally:
            _rm_skills(sname)

    def test_dispatch_degrade_excludes_user(self):
        repo_key = _repo_key()
        sname = f"au4040d_{_unique()}"
        try:
            sid_repo = _mk_skill("repo", repo_key, sname)
            _mk_skill("user", "424242", sname)
            res = udb.resolve_skill_dispatch(sname, 0, repo_key=repo_key,
                                             user_id="424242", allow_user=False)
            assert res["skill_id"] == sid_repo
            assert res["skill_source"] == "name_degraded"
        finally:
            _rm_skills(sname)

    def test_dispatch_user_only_unresolved(self):
        repo_key = _repo_key()
        sname = f"au4040uo_{_unique()}"
        try:
            _mk_skill("user", "424242", sname)
            res = udb.resolve_skill_dispatch(sname, 0, repo_key=repo_key,
                                             user_id="424242", allow_user=False)
            assert res["skill_id"] == 0
            assert res["skill_source"] == "unresolved"
        finally:
            _rm_skills(sname)


class TestNameChannelsPassAllowUserFalse:
    """R2：4 条场景名字通道都必须显式禁个人档。"""

    def test_apply_scene_channel(self, monkeypatch):
        import src.api.pipeline_config as pc
        import src.domains.mgmt.routes.scenes as sm
        import src.api.session_store as session_store

        repo_key = _repo_key()
        captured = {}

        def _fake_dispatch(*a, **k):
            captured.update(k)
            return {"skill_id": 0, "skill_name": a[0], "skill_path": a[0],
                    "degraded": True, "skill": None, "role_mismatch": False,
                    "skill_source": "unresolved"}

        monkeypatch.setattr(udb, "resolve_skill_dispatch", _fake_dispatch)
        monkeypatch.setattr(sm, "_resolve_repo_key", lambda r: repo_key)
        monkeypatch.setattr(pc, "get_pipeline_config", lambda sid, repo_key="": {
            "name": sid, "nodes": [{"id": "issue", "tag": "issue",
                                     "skill": "s4040", "skill_id": 0,
                                     "enabled": True}]})
        monkeypatch.setattr(session_store, "upsert_agent_session", lambda **k: None)
        from src.domains.mgmt.routes.scenes import apply_scene, ApplySceneRequest
        apply_scene("o", "r", ApplySceneRequest(scene_id=f"sc4040_{_unique()}"),
                    user={"username": "tester", "id": 1})
        assert captured.get("allow_user") is False

    def test_market_apply_channel(self, monkeypatch):
        import src.domains.mgmt.routes.scenes as sm

        tgt_repo = _repo_key()
        owner, name = tgt_repo.split(":", 1)[1].split("/")
        sname = f"mkt4040_{_unique()}"
        market_id = None
        try:
            _mk_skill("user", "424242", sname)
            market_id = udb.create_scene_market(
                name=f"mkt4040_{_unique()}", display_name="m",
                scope="repo", repo_key=tgt_repo, source_user_id=0,
                nodes_json=json.dumps([{"id": "issue", "tag": "issue",
                                        "skill": sname, "enabled": True}]))
            monkeypatch.setattr(sm, "_validate_scene_skill_scope",
                                lambda *a, **k: None)
            sm.apply_market_scene(market_id, user={"username": "me", "id": 1},
                                  owner=owner, repo=name)
            with db_lock:
                row = db.cursor().execute(
                    "SELECT nodes_json FROM devops_pipeline_scene "
                    "WHERE market_scene_id=? AND repo_key=? LIMIT 1",
                    (market_id, tgt_repo)).fetchone()
            nodes = json.loads(row[0])
            assert not nodes[0].get("skill_id"), "市场应用不得回填个人档 id"
        finally:
            with db_lock:
                db.cursor().execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?",
                                    (tgt_repo,))
                if market_id:
                    db.cursor().execute("DELETE FROM scene_market WHERE id=?", (market_id,))
                db.commit()
            _rm_skills(sname)

    def test_autopilot_and_dispatch_channels_source_guard(self):
        import inspect
        import src.domains.runtime.engine.scheduler as sched
        import src.domains.runtime.pipeline.event_pipeline as ep
        import src.domains.runtime.routes.webhook as wh
        assert "allow_user=False" in inspect.getsource(
            sched._execute_autopilot_remote), "Autopilot 入队预解析须禁个人档"
        assert inspect.getsource(ep).count("allow_user=False") >= 3, (
            "event_pipeline 派发/重派名字通道须禁个人档")
        assert "allow_user=False" in inspect.getsource(wh), (
            "webhook a2a 派发名字通道须禁个人档")


class TestMigration:
    """R3：存量 user 档 skill_id 幂等修复。"""

    def _run(self):
        from src.domains.mgmt.migrations.scene_skill_pending_repair import (
            repair_scene_user_skill_ids)
        return repair_scene_user_skill_ids()

    def test_rewrite_and_clear_with_pending(self):
        repo_key = _repo_key()
        scene_id = f"mig4040_{_unique()}"
        s1 = f"mig4040a_{_unique()}"
        s2 = f"mig4040b_{_unique()}"
        try:
            sid_repo = _mk_skill("repo", repo_key, s1)
            sid_u1 = _mk_skill("user", "424242", s1)
            sid_u2 = _mk_skill("user", "424242", s2)
            _insert_scene(scene_id, repo_key, [
                {"id": "issue", "tag": "issue", "skill": s1,
                 "skill_id": sid_u1, "enabled": True},
                {"id": "qa", "tag": "qa", "skill": s2,
                 "skill_id": sid_u2, "enabled": True},
            ])
            report = self._run()
            assert report["rewritten"] >= 1 and report["cleared"] >= 1
            nodes = _scene_nodes(scene_id)
            issue = next(n for n in nodes if n["id"] == "issue")
            qa = next(n for n in nodes if n["id"] == "qa")
            assert issue.get("skill_id") == sid_repo
            assert not issue.get("skill_pending")
            assert not qa.get("skill_id")
            assert qa.get("skill_pending") == s2
            # 幂等：第二次不变
            report2 = self._run()
            assert report2["rewritten"] == 0 and report2["cleared"] == 0
            assert report2["filled"] == 0 and report2["pending_marked"] == 0
            assert _scene_nodes(scene_id) == nodes
        finally:
            _rm_skills(s1, s2)
            _cleanup_scene(repo_key, scene_id)

    def test_already_cleared_history_row_gets_pending(self):
        """202611240002 已清 id 的历史行：仅 user 同名 → 补 skill_pending。"""
        repo_key = _repo_key()
        scene_id = f"mig4040h_{_unique()}"
        sname = f"mig4040h_{_unique()}"
        try:
            _mk_skill("user", "424242", sname)
            _insert_scene(scene_id, repo_key, [
                {"id": "issue", "tag": "issue", "skill": sname, "enabled": True}])
            self._run()
            node = _scene_nodes(scene_id)[0]
            assert not node.get("skill_id")
            assert node.get("skill_pending") == sname
        finally:
            _rm_skills(sname)
            _cleanup_scene(repo_key, scene_id)

    def test_market_user_row_keeps_user_skill(self):
        name = f"mig4040m_{_unique()}"
        sname = f"mig4040m_{_unique()}"
        market_id = None
        try:
            sid_u = _mk_skill("user", "424242", sname)
            with db_lock:
                c = db.cursor()
                c.execute(
                    "INSERT INTO scene_market (name, scope, source, source_user_id, "
                    "nodes_json, is_active, repo_key) VALUES (?, 'user', 'user', 424242, ?, 1, '')",
                    (name, json.dumps([{"id": "issue", "tag": "issue",
                                        "skill": sname, "skill_id": sid_u,
                                        "enabled": True}])))
                market_id = c.lastrowid
                db.commit()
            self._run()
            with db_lock:
                row = db.cursor().execute(
                    "SELECT nodes_json FROM scene_market WHERE id=?", (market_id,)).fetchone()
            assert json.loads(row[0])[0].get("skill_id") == sid_u
        finally:
            if market_id:
                with db_lock:
                    db.cursor().execute("DELETE FROM scene_market WHERE id=?", (market_id,))
                    db.commit()
            _rm_skills(sname)

    def test_979_backfill_no_user(self):
        """R4：#979 backfill 不再自动回填个人档（allow_user=False）。"""
        from src.api.db_setup import _backfill_scene_rows_skill_id

        repo_key = _repo_key()
        scene_id = f"bf4040_{_unique()}"
        sname = f"bf4040_{_unique()}"
        try:
            _mk_skill("user", "424242", sname)
            _insert_scene(scene_id, repo_key, [
                {"id": "issue", "tag": "issue", "skill": sname, "enabled": True}])
            with db_lock:
                row_id = db.cursor().execute(
                    "SELECT id FROM devops_pipeline_scene WHERE scene_id=?",
                    (scene_id,)).fetchone()[0]
            _backfill_scene_rows_skill_id(
                [(row_id, repo_key, 424242, json.dumps(_scene_nodes(scene_id)))],
                "UPDATE devops_pipeline_scene SET nodes_json=? WHERE id=?")
            assert not _scene_nodes(scene_id)[0].get("skill_id"), (
                "#979 backfill 不得自动回填 user 档")
        finally:
            _rm_skills(sname)
            _cleanup_scene(repo_key, scene_id)