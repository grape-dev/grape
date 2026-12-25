# -*- coding: utf-8 -*-
"""Issue #4040：场景技能解析单一化（按名禁个人档 + 显式 id 权威 + 存量回填修复）。

覆盖：
  R1 resolve_skill_id / resolve_skill_dispatch 的 allow_user 开关（默认 False 只认
     repo→official；True 才回到 #367 的个人优先）；
  R2 4 条名字通道（apply_scene 落 session / 市场模板应用 / Autopilot 入队预解析 /
     派发名字降级）显式传 allow_user=False；
  R3 幂等 migration：user 档 skill_id → 同名 repo/official 改写；否则清 id +
     skill_pending；连跑两次结果一致；
  R4 #979 backfill 改为 allow_user=False，不再自动回填个人档。
"""
import ast
import json
import os
import sqlite3
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest  # noqa: E402

from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.mgmt.user import db as udb  # noqa: E402


def _call_kwargs_in_func(rel_path, outer_func, callee):
    """读取 outer_func 函数体内对 callee 的调用 kwargs（按 AST，不跨函数）。"""
    path = os.path.join(os.path.dirname(__file__), "..", "..", rel_path)
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), filename=path)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef) or node.name != outer_func:
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            fn = sub.func
            name = fn.attr if isinstance(fn, ast.Attribute) else (
                fn.id if isinstance(fn, ast.Name) else "")
            if name != callee:
                continue
            kwargs = {}
            for kw in sub.keywords:
                if not kw.arg:
                    continue
                try:
                    kwargs[kw.arg] = ast.literal_eval(kw.value)
                except Exception:  # noqa: BLE001 - 非字面量参数只记录存在性
                    kwargs[kw.arg] = object()
            found.append(kwargs)
        break
    return found


def _call_kwargs(rel_path, func_name):
    """按 AST 读取模块内对 func_name 的调用关键字（直接断言调用 kwargs）。

    不用 ``inspect.getsource().count(...)``：注释/字符串中的同名文本会误命中，
    且与具体调用点弱绑定。
    """
    path = os.path.join(os.path.dirname(__file__), "..", "..", rel_path)
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), filename=path)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if isinstance(fn, ast.Attribute):
            name = fn.attr
        elif isinstance(fn, ast.Name):
            name = fn.id
        else:
            continue
        if name != func_name:
            continue
        kwargs = {}
        for kw in node.keywords:
            if not kw.arg:
                continue
            try:
                kwargs[kw.arg] = ast.literal_eval(kw.value)
            except Exception:  # noqa: BLE001 - 非字面量参数只记录存在性
                kwargs[kw.arg] = object()
        found.append(kwargs)
    return found


def _mem_conn(scene_rows=(), market_rows=()):
    """隔离迁移用例用的内存库（只放种子行，report 计数确定）。技能仍在主库。"""
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.executescript("""
    CREATE TABLE devops_pipeline_scene (
        id INTEGER PRIMARY KEY, scene_id TEXT, repo_key TEXT,
        nodes_json TEXT, is_active INTEGER DEFAULT 1);
    CREATE TABLE scene_market (
        id INTEGER PRIMARY KEY, repo_key TEXT, source_user_id INTEGER DEFAULT 0,
        nodes_json TEXT);
    """)
    for scene_id, repo_key, nodes in scene_rows:
        conn.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, repo_key, nodes_json) "
            "VALUES (?,?,?)", (scene_id, repo_key, json.dumps(nodes)))
    for market_id, repo_key, source_user_id, nodes in market_rows:
        conn.execute(
            "INSERT INTO scene_market (id, repo_key, source_user_id, nodes_json) "
            "VALUES (?,?,?,?)",
            (market_id, repo_key, source_user_id, json.dumps(nodes)))
    conn.commit()
    return conn


def _mem_nodes(conn, scene_id):
    row = conn.execute(
        "SELECT nodes_json FROM devops_pipeline_scene WHERE scene_id=?",
        (scene_id,)).fetchone()
    return json.loads(row[0]) if row else None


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
    from src.domains.mgmt.pipeline_config import invalidate_scene_cache
    invalidate_scene_cache(scene_id, repo_key)


class TestAllowUserSwitch:
    """R1：默认 False 只认 repo→official，个人档必须显式 allow_user=True。"""

    def test_default_excludes_user_scope(self):
        repo_key = _repo_key()
        sname = f"au4040_{_unique()}"
        try:
            sid_u = _mk_skill("user", "424242", sname)
            sid_o = _mk_skill("official", "", sname)
            # 默认（漏传 allow_user）：不命中个人档，落到 official
            assert udb.resolve_skill_id(sname, repo_key=repo_key,
                                        user_id="424242") == sid_o
            # 个人上下文显式开启：回到 #367 个人优先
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

    def test_dispatch_allow_user_true_wires_user_id(self):
        """allow_user 不再是空转参数：显式 True 时 user_id 参与名字解析。"""
        repo_key = _repo_key()
        sname = f"au4040ut_{_unique()}"
        try:
            sid_u = _mk_skill("user", "424242", sname)
            res = udb.resolve_skill_dispatch(sname, 0, repo_key=repo_key,
                                             user_id="424242", allow_user=True)
            assert res["skill_id"] == sid_u
            assert res["skill_source"] == "name_degraded"
        finally:
            _rm_skills(sname)

    def test_detail_actual_scope_matches_dispatch(self):
        """detail.scope_check.actual_scope 与实际派发口径对拍（R6）。"""
        from src.domains.mgmt.routes.scenes import get_scene_detail
        from src.domains.mgmt.pipeline_config import invalidate_scene_cache
        repo_key = _repo_key()
        owner, name = repo_key.split(":", 1)[1].split("/")
        scene_id = f"sc4040cmp_{_unique()}"
        s_repo = f"cmp4040r_{_unique()}"
        s_user = f"cmp4040u_{_unique()}"
        try:
            sid_repo = _mk_skill("repo", repo_key, s_repo)
            _mk_skill("user", "424242", s_user)
            _insert_scene(scene_id, repo_key, [
                {"id": "issue", "tag": "issue", "skill": s_repo, "enabled": True},
                {"id": "qa", "tag": "qa", "skill": s_user, "enabled": True},
            ])
            invalidate_scene_cache(scene_id, repo_key)
            detail = get_scene_detail(
                scene_id, repo=f"{owner}/{name}", user={"username": "me", "id": 1})
            by_tag = {n["tag"]: n for n in detail["nodes"]}

            repo_check = by_tag["issue"]["scope_check"]
            res_repo = udb.resolve_skill_dispatch(
                s_repo, 0, repo_key=repo_key, user_id="424242", allow_user=False)
            assert repo_check["ok"] is True
            assert repo_check["actual_scope"] == "repo"
            assert res_repo["skill_id"] == sid_repo

            user_check = by_tag["qa"]["scope_check"]
            res_user = udb.resolve_skill_dispatch(
                s_user, 0, repo_key=repo_key, user_id="424242", allow_user=False)
            assert user_check["ok"] is False
            assert user_check["actual_scope"] == "user"
            assert res_user["skill_id"] == 0
            assert res_user["skill_source"] == "unresolved"
        finally:
            _rm_skills(s_repo, s_user)
            _cleanup_scene(repo_key, scene_id)


class TestNameChannelsPassAllowUserFalse:
    """R2：4 条场景名字通道都必须显式禁个人档。"""

    def test_apply_scene_channel(self, monkeypatch):
        import src.domains.mgmt.pipeline_config as pc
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
        """AST 断言调用 kwargs（不用 getsource 文本计数）。"""
        sched_resolve = _call_kwargs(
            "src/domains/runtime/engine/scheduler.py", "resolve_skill_id")
        assert sched_resolve and all(
            kw.get("allow_user") is False for kw in sched_resolve), (
            "Autopilot 预解析须禁个人档")
        sched_enqueue = _call_kwargs(
            "src/domains/runtime/engine/scheduler.py", "enqueue_task")
        assert sched_enqueue and all(
            kw.get("allow_user") is False for kw in sched_enqueue), (
            "Autopilot 入队须透传 allow_user=False，避免 service 按名回退")

        ep_dispatch = _call_kwargs(
            "src/domains/runtime/pipeline/event_pipeline.py",
            "resolve_skill_dispatch")
        assert ep_dispatch and all(
            kw.get("allow_user") is False for kw in ep_dispatch), (
            "event_pipeline 派发名字通道须禁个人档")
        # VOD 重派改为按节点显式 skill_id 派发（resolve_skill_dispatch 已在上一段守到），
        # 这里守「不得再残留按名解析」——按名解析是个人档被静默放行/拦不住的源头。
        ep_redispatch = _call_kwargs_in_func(
            "src/domains/runtime/pipeline/event_pipeline.py",
            "_redispatch_vod_after_recommend", "resolve_skill_id")
        assert not ep_redispatch, (
            "VOD 重派不得按名解析技能，须用节点 skill_id 走 resolve_skill_dispatch")
        ep_enqueue = _call_kwargs(
            "src/domains/runtime/pipeline/event_pipeline.py", "enqueue_task")
        assert ep_enqueue and all(
            kw.get("allow_user") is False for kw in ep_enqueue), (
            "event_pipeline 入队须透传 allow_user=False 并落任务行口径")
        ep_gate = _call_kwargs(
            "src/domains/runtime/pipeline/event_pipeline.py",
            "verify_skill_materializable")
        assert ep_gate and all(
            kw.get("allow_user") is False for kw in ep_gate), (
            "event_pipeline 物化门禁须与派发同口径禁个人档")

        wh_dispatch = _call_kwargs(
            "src/domains/runtime/routes/webhook.py", "resolve_skill_dispatch")
        assert wh_dispatch and all(
            kw.get("allow_user") is False for kw in wh_dispatch), (
            "webhook a2a 派发名字通道须禁个人档")


class TestMigration:
    """R3：存量 user 档 skill_id 幂等修复。"""

    def _run(self, conn=None):
        from src.domains.mgmt.migrations.scene_skill_pending_repair import (
            repair_scene_user_skill_ids)
        return repair_scene_user_skill_ids(conn)

    def test_rewrite_and_clear_with_pending(self):
        repo_key = _repo_key()
        scene_id = f"mig4040_{_unique()}"
        s1 = f"mig4040a_{_unique()}"
        s2 = f"mig4040b_{_unique()}"
        try:
            sid_repo = _mk_skill("repo", repo_key, s1)
            sid_u1 = _mk_skill("user", "424242", s1)
            sid_u2 = _mk_skill("user", "424242", s2)
            # 隔离内存库：report 计数只被种子行影响（不随共享库存量行漂移）
            conn = _mem_conn(scene_rows=[(scene_id, repo_key, [
                {"id": "issue", "tag": "issue", "skill": s1,
                 "skill_id": sid_u1, "enabled": True},
                {"id": "qa", "tag": "qa", "skill": s2,
                 "skill_id": sid_u2, "enabled": True},
            ])])
            report = self._run(conn)
            # oracle 更新依据 #4041 主人拍板（放行口径获胜）：有效 user 档 skill_id
            # 是显式绑定，迁移不再改绑/剥离，只清悬空 id。
            assert report["rewritten"] == 0 and report["cleared"] == 0
            assert report.get("user_kept", 0) == 2
            nodes = _mem_nodes(conn, scene_id)
            issue = next(n for n in nodes if n["id"] == "issue")
            qa = next(n for n in nodes if n["id"] == "qa")
            assert issue.get("skill_id") == sid_u1
            assert qa.get("skill_id") == sid_u2
            assert not issue.get("skill_pending") and not qa.get("skill_pending")
            # 幂等：第二次不变
            report2 = self._run(conn)
            assert report2["rewritten"] == 0 and report2["cleared"] == 0
            assert report2["filled"] == 0 and report2["pending_marked"] == 0
            assert _mem_nodes(conn, scene_id) == nodes
        finally:
            _rm_skills(s1, s2)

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
                    (name, json.dumps([
                        {"id": "issue", "tag": "issue", "skill": sname,
                         "skill_id": sid_u, "enabled": True},
                        # 仅名字节点：user 市场行沿用 source_user_id 解析本人技能
                        {"id": "qa", "tag": "qa", "skill": sname, "enabled": True}])))
                market_id = c.lastrowid
                db.commit()
            self._run()
            with db_lock:
                row = db.cursor().execute(
                    "SELECT nodes_json FROM scene_market WHERE id=?", (market_id,)).fetchone()
            nodes = json.loads(row[0])
            assert nodes[0].get("skill_id") == sid_u
            assert nodes[1].get("skill_id") == sid_u, (
                "user 市场行仅名字节点应沿用 source_user_id 回填本人技能")
        finally:
            if market_id:
                with db_lock:
                    db.cursor().execute("DELETE FROM scene_market WHERE id=?", (market_id,))
                    db.commit()
            _rm_skills(sname)

    def test_legacy_migration_only_clears_id(self):
        """202611240002（旧迁移）只清 id，pending 语义统一由 202611260018 负责。"""
        from src.domains.mgmt.migrations.scene_nodes_skill_id_repo_scope import (
            backfill_scene_nodes_skill_id)
        from src.domains.mgmt.migrations.scene_skill_pending_repair import (
            repair_scene_user_skill_ids)
        repo_key = _repo_key()
        scene_id = f"mig4040old_{_unique()}"
        s_repo = f"mig4040or_{_unique()}"
        s_user = f"mig4040ou_{_unique()}"
        try:
            sid_repo = _mk_skill("repo", repo_key, s_repo)
            sid_u = _mk_skill("user", "424242", s_user)
            conn = _mem_conn(scene_rows=[(scene_id, repo_key, [
                {"id": "issue", "tag": "issue", "skill": s_repo,
                 "skill_id": sid_repo, "skill_pending": s_repo, "enabled": True},
                {"id": "qa", "tag": "qa", "skill": s_user,
                 "skill_id": sid_u, "enabled": True},
            ])])
            backfill_scene_nodes_skill_id(conn)
            nodes = _mem_nodes(conn, scene_id)
            issue = next(n for n in nodes if n["id"] == "issue")
            qa = next(n for n in nodes if n["id"] == "qa")
            assert issue.get("skill_id") == sid_repo
            # 旧迁移不再维护 pending：已收敛节点保留历史 pending，交给新迁移清
            assert issue.get("skill_pending") == s_repo
            # oracle 更新依据 #4041 主人拍板：有效 user 档显式绑定不再被剥离
            assert qa.get("skill_id") == sid_u
            assert not qa.get("skill_pending")
            # 新迁移清已收敛节点的过期 pending，user 显式绑定保留
            repair_scene_user_skill_ids(conn)
            nodes = _mem_nodes(conn, scene_id)
            issue = next(n for n in nodes if n["id"] == "issue")
            qa = next(n for n in nodes if n["id"] == "qa")
            assert "skill_pending" not in issue, "新迁移清掉已收敛节点的过期 pending"
            assert qa.get("skill_id") == sid_u
            assert not qa.get("skill_pending")
        finally:
            _rm_skills(s_repo, s_user)

    def test_persist_scene_skill_ids_clears_pending(self):
        """保存/应用链路 `_persist_scene_skill_ids` 收敛后清 pending。"""
        from src.domains.mgmt.routes.scenes import _persist_scene_skill_ids
        repo_key = _repo_key()
        sname = f"mig4040p_{_unique()}"
        try:
            sid_repo = _mk_skill("repo", repo_key, sname)
            nodes = [{"id": "issue", "tag": "issue", "skill": sname,
                      "skill_id": sid_repo, "skill_pending": sname, "enabled": True}]
            changed = _persist_scene_skill_ids(
                nodes, repo_key, scene_id=f"sc4040p_{_unique()}")
            assert nodes[0].get("skill_id") == sid_repo
            assert "skill_pending" not in nodes[0], (
                "已收敛到 repo 档后必须清掉待重选标记")
            assert changed >= 1
        finally:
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
