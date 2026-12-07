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
import json
import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest

from src.kernel.session_manager import db, db_lock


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

def _stub_pool_capability(monkeypatch):
    from src.domains.mgmt.routes import scenes as _scenes_mod

    monkeypatch.setattr(
        _scenes_mod._rt_scenes, "pool_capability_snapshot",
        lambda role: (1, 1, True))


def _scene_nodes(scene_id):
    import json
    with db_lock:
        row = db.cursor().execute(
            "SELECT nodes_json FROM devops_pipeline_scene WHERE scene_id=?",
            (scene_id,)).fetchone()
    return json.loads(row[0]) if row else None


def _cleanup_scene(scene_id):
    with db_lock:
        db.cursor().execute(
            "DELETE FROM devops_pipeline_scene WHERE scene_id=?", (scene_id,))
        db.commit()


class TestSaveValidationWiring:
    """Spec-2 回归：保存校验与详情/派发同口径（scene_id + operator），
    创建者（非仓库属主）本人的 user 技能保存不再 400，且存名必存 id。"""

    def test_create_scene_allows_member_owned_user_skill(self, monkeypatch):
        _stub_pool_capability(monkeypatch)
        from src.domains.mgmt.routes.scenes import (
            CreateSceneRequest,
            SceneNodeInput,
            create_scene,
        )
        repo_owner_name = f"rowner5187-{_unique()}"
        member_name = f"member5187-{_unique()}"
        repo_owner_uid = _mk_account(repo_owner_name)
        member_uid = _mk_account(member_name)
        repo_key = _repo_key(repo_owner_name)
        owner_part, repo_part = repo_key.split(":", 1)[1].split("/")
        scene_id = f"sc5187_{_unique()}"
        sname = f"usk5187_{_unique()}"
        try:
            sid = _mk_skill("user", member_uid, sname)
            body = CreateSceneRequest(
                scene_id=scene_id, name=scene_id,
                nodes=[SceneNodeInput(id="issue", tag="issue", skill=sname)])
            # 操作者是成员（非仓库属主）；修复前保存校验无 operator/scene_id → 400。
            create_scene(body, user={"username": member_name, "id": int(member_uid)},
                         repo=f"{owner_part}/{repo_part}")
            nodes = _scene_nodes(scene_id)
            assert nodes and int(nodes[0].get("skill_id") or 0) == sid, (
                f"保存后应固化 user skill_id={sid}, got={nodes}")
        finally:
            _cleanup_scene(scene_id)
            _rm_skill(sname)
            _rm_account(member_uid)
            _rm_account(repo_owner_uid)

    def test_validate_rejects_when_operator_not_owner(self):
        from fastapi import HTTPException

        from src.domains.mgmt.routes.scenes import _validate_scene_skill_scope
        repo_owner_uid = _mk_account(f"rowner5187-{_unique()}")
        other_uid = _mk_account(f"other5187-{_unique()}")
        repo_key = _repo_key(f"ro5187-{_unique()}")
        sname = f"usk5187_{_unique()}"
        try:
            _mk_skill("user", "987654", sname)
            with pytest.raises(HTTPException) as ei:
                _validate_scene_skill_scope(
                    [{"id": "issue", "tag": "issue", "skill": sname}],
                    repo_key, scene_id="sc-x", operator_id=other_uid)
            assert ei.value.status_code == 400
        finally:
            _rm_skill(sname)
            _rm_account(repo_owner_uid)
            _rm_account(other_uid)


class TestBackfillPriority:
    """Spec-3 回归：同名 repo + user 档并存时，存量回填必须优先 repo（#4040）。"""

    def test_repo_scope_wins_over_same_name_user_scope(self):
        import importlib.util
        import os as _os
        path = _os.path.join(_os.path.dirname(__file__), "..", "..",
                             "scripts", "backfill_scene_nodes_skill_id.py")
        spec = importlib.util.spec_from_file_location("bf5187", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        repo_key = _repo_key(f"o5187-{_unique()}")
        sname = f"dup5187_{_unique()}"
        uid = _mk_account(f"op5187-{_unique()}")
        try:
            repo_sid = _mk_skill("repo", repo_key, sname)
            user_sid = _mk_skill("user", uid, sname)
            changed, nodes, cands = mod._scan_row(
                "devops_pipeline_scene", 1, "sc-1", repo_key, int(uid),
                json.dumps([{"id": "issue", "tag": "issue", "skill": sname}]))
            assert changed is True
            assert nodes[0]["skill_id"] == repo_sid
            assert nodes[0]["skill_id"] != user_sid
            assert cands[0]["scope"] == "repo"
        finally:
            _rm_skill(sname)
            _rm_account(uid)
