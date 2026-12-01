# -*- coding: utf-8 -*-
"""Issue #5187：repo 级场景按名绑定 user 级技能，owner 可用时放行 + 可操作修法。

覆盖：
  R1 ``scene_skill_scope.evaluate``：显式绑定且技能 owner 对当前仓库属主/操作者
     可用 → 放行（source=name_user_owner）；owner 不可用 → 仍拒绝（回归 #1758）；
  R2 ``scene_targets._node_scope_check``：不可解析时 scope_check 透出
     suggestion / rebind_candidates；
  R3 ``scene_targets.resolve_scene_targets``：owner 可用的 user 技能节点进入
     valid_targets；
  R4 ``fill_scene_nodes_skill_id``：显式 user 档绑定（owner 可用）存名必存 id，
     owner 不可用则不回填（与判官口径一致）；
  R5 显式有效 skill_id 的 user 技能仍放行（回归 #4041）。
"""
import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest  # noqa: E402

from src.kernel.session_manager import db, db_lock  # noqa: E402


def _unique():
    return uuid.uuid4().hex[:10]


def _mk_account(username):
    """插入账号行，返回其 id（owner 可用性的仓库属主锚点）。"""
    uid = str(uuid.uuid4().int % 1000000000 + 1)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_accounts (id, username, password_hash, status) "
            "VALUES (?,?,'',1)", (uid, username))
        db.commit()
    return uid


def _rm_account(uid):
    with db_lock:
        db.cursor().execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
        db.commit()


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


def _repo_key(owner):
    return f"gitcode:{owner}/r-{_unique()}"


class TestOwnerAvailableNameBinding:
    def test_name_only_user_skill_owner_is_repo_owner_allowed(self):
        from src.api.scene_skill_scope import evaluate
        owner = f"o5187-{_unique()}"
        s = f"usk5187_{_unique()}"
        uid = _mk_account(owner)
        try:
            _mk_skill("user", uid, s)
            ev = evaluate({"id": "issue", "tag": "issue", "skill": s},
                          _repo_key(owner), "repo")
            assert ev["ok"] is True
            assert ev["source"] == "name_user_owner"
            assert ev["actual_scope"] == "user"
            assert ev["owner"] == uid
        finally:
            _rm_skill(s)
            _rm_account(uid)

    def test_name_only_user_skill_owner_is_operator_allowed(self):
        from src.api.scene_skill_scope import evaluate
        s = f"usk5187_{_unique()}"
        uid = _mk_account(f"op5187-{_unique()}")
        try:
            _mk_skill("user", uid, s)
            ev = evaluate({"id": "issue", "tag": "issue", "skill": s},
                          _repo_key(f"other-{_unique()}"), "repo",
                          operator_id=uid)
            assert ev["ok"] is True
            assert ev["source"] == "name_user_owner"
        finally:
            _rm_skill(s)
            _rm_account(uid)

    def test_name_only_user_skill_other_owner_still_rejected(self):
        from src.api.scene_skill_scope import evaluate
        s = f"usk5187_{_unique()}"
        try:
            _mk_skill("user", "987654", s)
            ev = evaluate({"id": "issue", "tag": "issue", "skill": s},
                          _repo_key(f"o5187-{_unique()}"), "repo")
            assert ev["ok"] is False
            assert ev["source"] == "name"
            assert "scope 不匹配" in ev["reason"]
        finally:
            _rm_skill(s)


class TestScopeCheckSuggestion:
    def test_unresolvable_user_skill_exposes_actionable_hint(self):
        from src.api.scene_targets import _node_scope_check
        s = f"usk5187_{_unique()}"
        try:
            _mk_skill("user", "987654", s)
            out = _node_scope_check(
                {"id": "issue", "tag": "issue", "skill": s},
                _repo_key(f"o5187-{_unique()}"))
            assert out["resolvable"] is False
            sc = out["scope_check"]
            assert sc["suggestion"]
            assert "repo" in sc["suggestion"]
            assert "skill_id" in sc["suggestion"]
            assert sc["rebind_candidates"] is not None
        finally:
            _rm_skill(s)

    def test_resolvable_node_has_empty_suggestion(self):
        from src.api.scene_targets import _node_scope_check
        s = f"usk5187_{_unique()}"
        owner = f"o5187-{_unique()}"
        uid = _mk_account(owner)
        try:
            _mk_skill("user", uid, s)
            out = _node_scope_check(
                {"id": "issue", "tag": "issue", "skill": s},
                _repo_key(owner))
            assert out["resolvable"] is True
            assert out["scope_check"]["suggestion"] == ""
        finally:
            _rm_skill(s)
            _rm_account(uid)


class TestValidTargets:
    def test_owner_available_user_skill_enters_valid_targets(self):
        from src.api.scene_targets import resolve_scene_targets
        s = f"usk5187_{_unique()}"
        owner = f"o5187-{_unique()}"
        uid = _mk_account(owner)
        try:
            _mk_skill("user", uid, s)
            cfg = {"scene_id": "default", "nodes": [
                {"id": "vod", "tag": "vod", "skill": ""},
                {"id": "issue", "tag": "issue", "skill": s, "enabled": True},
            ]}
            res = resolve_scene_targets("default", _repo_key(owner), cfg=cfg)
            assert "issue" in res["valid_targets"]
        finally:
            _rm_skill(s)
            _rm_account(uid)


class TestFillExplicitUserSkillId:
    def test_owner_available_user_skill_backfilled(self):
        from src.domains.mgmt.pipeline_config import fill_scene_nodes_skill_id
        s = f"usk5187_{_unique()}"
        owner = f"o5187-{_unique()}"
        uid = _mk_account(owner)
        try:
            sid = _mk_skill("user", uid, s)
            out = fill_scene_nodes_skill_id(
                [{"id": "issue", "tag": "issue", "skill": s}],
                _repo_key(owner), user_id=int(uid))
            assert int(out[0].get("skill_id") or 0) == sid
        finally:
            _rm_skill(s)
            _rm_account(uid)

    def test_other_owner_user_skill_not_backfilled(self):
        from src.domains.mgmt.pipeline_config import fill_scene_nodes_skill_id
        s = f"usk5187_{_unique()}"
        uid = _mk_account(f"op5187-{_unique()}")
        try:
            _mk_skill("user", "987654", s)
            out = fill_scene_nodes_skill_id(
                [{"id": "issue", "tag": "issue", "skill": s}],
                _repo_key(f"o5187-{_unique()}"), user_id=int(uid))
            assert not out[0].get("skill_id")
        finally:
            _rm_skill(s)
            _rm_account(uid)


class TestExplicitSkillIdRegression:
    def test_explicit_user_skill_id_still_allowed(self):
        """回归 #4041：显式有效 skill_id 的 user 技能放行口径不变。"""
        from src.api.scene_skill_scope import evaluate
        s = f"usk5187_{_unique()}"
        try:
            sid = _mk_skill("user", "42", s)
            ev = evaluate({"id": "issue", "tag": "issue", "skill": s,
                           "skill_id": sid}, _repo_key(f"o5187-{_unique()}"),
                          "repo")
            assert ev["ok"] is True
            assert ev["source"] == "skill_id"
        finally:
            _rm_skill(s)