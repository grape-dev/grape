import datetime
import json

import pytest
from fastapi import HTTPException

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import engine_select as es


@pytest.fixture(autouse=True)
def _clean_tables(monkeypatch):
    monkeypatch.setenv("GRAPE_PIPELINE_MODE", "legacy")
    with db_lock:
        c = db.cursor()
        for t in ("agent_runtimes", "runtime_credentials", "devops_pipeline_scene",
                   "unified_user_mapping", "user_repos", "engine_capabilities"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key LIKE '955/%' OR repo_key LIKE 'gitcode:955/%'")
            except Exception:
                pass
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        for t in ("agent_runtimes", "runtime_credentials", "devops_pipeline_scene",
                   "unified_user_mapping", "user_repos", "engine_capabilities"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key LIKE '955/%' OR repo_key LIKE 'gitcode:955/%'")
            except Exception:
                pass
        db.commit()


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _mk_cred(name, scope="global", owner_id=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_id, owner_name, status) "
            "VALUES (?,?,?,?,?,?, 'active')",
            ("h" + name, name, "dev-" + name, scope, owner_id, "tester"))
        cid = c.lastrowid
        db.commit()
        return cid


def _mk_engine(name, *, credential_id, cap_tags=("all",), status="online", healthy=1) -> int:
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, status, healthy, installed, last_seen_at, scope, owner_id) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (name, name, credential_id, status, healthy, 1, _now(), "global", ""))
        rid = c.lastrowid
        for t in cap_tags:
            c.execute(
                "INSERT OR IGNORE INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?, ?, 1)",
                (rid, t))
        db.commit()
        return rid


def _seed_repo_member(user_id=1):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR IGNORE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES ('gitcode:955/repo', '955', 'repo', 'repo')")
        try:
            c.execute("INSERT OR IGNORE INTO user_repos (user_id, repo_key, owner, name, is_join) "
                      "VALUES (?, 'gitcode:955/repo', '955', 'repo', 1)", (user_id,))
        except Exception:
            pass
        db.commit()


def _mk_scene(scene_id, nodes, repo_key="955/repo", user_id=1):
    _seed_repo_member(user_id)
    from src.domains.mgmt.pipeline_config import create_custom_scene
    create_custom_scene(scene_id=scene_id, name=scene_id, description="",
                        repo_key=repo_key, nodes=nodes)


class TestSceneNodeRoleValidation:

    def test_invalid_role_rejected_400(self):
        from src.domains.mgmt.routes.scenes import _validate_scene_node_roles
        with pytest.raises(HTTPException) as ei:
            _validate_scene_node_roles([{"id": "prepare", "tag": "准备工作"}])
        assert ei.value.status_code == 400
        msg = ei.value.detail["message"]
        assert "prepare" in msg
        for role in ("chat", "coding", "issue", "qa", "sre", "vod"):
            assert role in msg

    def test_chinese_tag_with_valid_id_passes(self):
        from src.domains.mgmt.routes.scenes import _validate_scene_node_roles
        _validate_scene_node_roles([{"id": "vod", "tag": "准备工作", "skill": "vod"}])

    def test_chat_role_passes(self):
        from src.domains.mgmt.routes.scenes import _validate_scene_node_roles
        _validate_scene_node_roles([{"id": "chat", "tag": "对话阶段"}])

    def test_create_scene_invalid_role_400(self):
        from src.domains.mgmt.routes.scenes import create_scene, CreateSceneRequest, SceneNodeInput
        _seed_repo_member()
        body = CreateSceneRequest(
            name="t955", nodes=[SceneNodeInput(id="prepare", tag="准备工作", skill="vod")])
        with pytest.raises(HTTPException) as ei:
            create_scene(body, user={"username": "tester", "id": 1}, repo="955/repo")
        assert ei.value.status_code == 400
        assert "prepare" in ei.value.detail["message"]

    def test_update_scene_invalid_role_400(self):
        from src.domains.mgmt.pipeline_config import create_custom_scene
        from src.domains.mgmt.routes.scenes import update_scene, UpdateSceneRequest, SceneNodeInput
        _seed_repo_member()
        create_custom_scene(scene_id="s955-upd", name="s955-upd", description="",
                            repo_key="gitcode:955/repo",
                            nodes=[{"id": "vod", "tag": "vod", "skill": "vod"}])
        body = UpdateSceneRequest(
            nodes=[SceneNodeInput(id="bad_role", tag="阶段", skill="vod")])
        with pytest.raises(HTTPException) as ei:
            update_scene("s955-upd", body, user={"username": "tester", "id": 1}, repo="955/repo")
        assert ei.value.status_code == 400
        assert "bad_role" in ei.value.detail["message"]

    def test_role_source_single_definition(self):
        from src.domains.mgmt.routes.scenes import _validate_scene_node_roles
        from src.domains.runtime.engine.engine_select import KNOWN_AGENT_ROLES
        with pytest.raises(HTTPException) as ei:
            _validate_scene_node_roles([{"id": "drift_probe_role", "tag": "x"}])
        msg = ei.value.detail["message"]
        for role in KNOWN_AGENT_ROLES:
            assert role in msg


class TestEngineBindingIdFirst:

    def test_binding_chinese_tag_id_role_bound(self):
        eng = _mk_engine("opencode-955a", credential_id=_mk_cred("c-955a"), cap_tags=("vod",))
        _mk_scene("s955-bind", [{"id": "vod", "tag": "准备工作", "skill": "vod",
                                 "mode": "emit", "next": "done", "handoff": "complete",
                                 "engine_runtime_ids": [eng]}])
        from src.domains.mgmt.pipeline_config import get_scene_engine_binding
        b = get_scene_engine_binding("s955-bind", "vod", repo_key="955/repo", user_id=1)
        assert b["status"] == "bound"
        assert b["engine_ids"] == [eng]

    def test_binding_tag_fallback_legacy(self):
        eng = _mk_engine("opencode-955b", credential_id=_mk_cred("c-955b"), cap_tags=("issue",))
        _mk_scene("s955-fb", [{"id": "stage_1", "tag": "issue", "skill": "issue-advance",
                               "mode": "emit", "next": "done", "handoff": "complete",
                               "engine_runtime_ids": [eng]}])
        from src.domains.mgmt.pipeline_config import get_scene_engine_binding
        b = get_scene_engine_binding("s955-fb", "issue", repo_key="955/repo", user_id=1)
        assert b["status"] == "bound"
        assert b["engine_ids"] == [eng]

    def test_get_node_by_tag_id_first(self):
        _mk_scene("s955-nbt", [
            {"id": "vod", "tag": "需求收敛", "skill": "vod", "mode": "emit",
             "next": "coding", "handoff": "a2a"},
            {"id": "coding", "tag": "开发阶段", "skill": "implementation", "mode": "emit",
             "next": "done", "handoff": "complete"}])
        from src.domains.mgmt.pipeline_config import get_node_by_tag
        node = get_node_by_tag("s955-nbt", "coding", repo_key="955/repo")
        assert node is not None
        assert node["skill"] == "implementation"

    def test_get_node_by_tag_tag_fallback(self):
        _mk_scene("s955-nbt2", [
            {"id": "stage_x", "tag": "coding", "skill": "impl-x", "mode": "emit",
             "next": "done", "handoff": "complete"}])
        from src.domains.mgmt.pipeline_config import get_node_by_tag
        node = get_node_by_tag("s955-nbt2", "coding", repo_key="955/repo")
        assert node is not None
        assert node["skill"] == "impl-x"


class TestSyntheticDispatchNoBroadcast:

    def test_pool_engine_ids_contains_bound_engine(self):
        eng = _mk_engine("opencode-955p", credential_id=_mk_cred("c-955p"), cap_tags=("vod",))
        _mk_scene("s955-pool", [{"id": "vod", "tag": "准备工作", "skill": "vod",
                                 "mode": "emit", "next": "done", "handoff": "complete",
                                 "engine_runtime_ids": [eng]}])
        result = es.get_scene_pool_engine_ids("s955-pool", "vod", repo_key="955/repo", user_id=1)
        assert result is not None and json.loads(result) == [eng]

    def test_pool_engine_ids_tag_fallback_legacy(self):
        eng = _mk_engine("opencode-955q", credential_id=_mk_cred("c-955q"), cap_tags=("qa",))
        _mk_scene("s955-pool2", [{"id": "st1", "tag": "qa", "skill": "qa",
                                  "mode": "emit", "next": "done", "handoff": "complete",
                                  "engine_runtime_ids": [eng]}])
        result = es.get_scene_pool_engine_ids("s955-pool2", "qa", repo_key="955/repo", user_id=1)
        assert result is not None and json.loads(result) == [eng]

    def test_role_only_node_unbound_broadcast(self):
        _mk_scene("s955-unb", [{"id": "vod", "tag": "准备工作", "skill": "vod",
                                "mode": "emit", "next": "done", "handoff": "complete",
                                "engine_runtime_ids": []}])
        assert es.get_scene_pool_engine_ids("s955-unb", "vod", repo_key="955/repo", user_id=1) == ""


class TestValidateSceneEngineIdsCapability:

    def test_all_capability_wildcard_allowed(self):
        eng = _mk_engine("opencode-955w", credential_id=_mk_cred("c-955w"), cap_tags=("all",))
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        _validate_scene_engine_ids(
            [{"id": "coding", "tag": "开发阶段", "skill": "implementation",
              "engine_runtime_ids": [eng]}], "gitcode:955/repo")

    def test_role_capability_passes_with_chinese_tag(self):
        eng = _mk_engine("opencode-955r", credential_id=_mk_cred("c-955r"), cap_tags=("coding",))
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        _validate_scene_engine_ids(
            [{"id": "coding", "tag": "开发阶段", "skill": "implementation",
              "engine_runtime_ids": [eng]}], "gitcode:955/repo")

    def test_display_tag_capability_not_accepted(self):
        eng = _mk_engine("opencode-955t", credential_id=_mk_cred("c-955t"), cap_tags=("开发阶段",))
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        with pytest.raises(HTTPException) as ei:
            _validate_scene_engine_ids(
                [{"id": "coding", "tag": "开发阶段", "skill": "implementation",
                  "engine_runtime_ids": [eng]}], "gitcode:955/repo")
        assert ei.value.status_code == 400

    def test_tag_only_legacy_payload_sre_guard_kept(self):
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        with pytest.raises(HTTPException) as ei:
            _validate_scene_engine_ids(
                [{"tag": "sre", "enabled": True, "engine_runtime_ids": []}],
                "gitcode:955/repo")
        assert ei.value.status_code == 400


class TestMarketSceneRoleValidation:

    def test_market_create_invalid_role_400(self):
        from src.domains.mgmt.routes.scenes import create_market_scene, CreateMarketSceneRequest
        body = CreateMarketSceneRequest(
            name="mkt955bad",
            nodes=[{"id": "prepare", "tag": "准备工作", "skill": "vod"}])
        with pytest.raises(HTTPException) as ei:
            create_market_scene(body, user={"username": "tester", "id": 1}, repo="955/repo")
        assert ei.value.status_code == 400
        assert "prepare" in ei.value.detail["message"]

    def test_market_update_invalid_role_400(self, monkeypatch):
        from src.domains.mgmt.routes.scenes import update_market_scene, UpdateMarketSceneRequest
        import src.domains.mgmt.user.db as user_db
        monkeypatch.setattr(user_db, "get_scene_market_by_id",
                            lambda mid: {"id": mid, "scope": "repo", "name": "mkt",
                                         "source_user_id": 1})
        body = UpdateMarketSceneRequest(
            nodes=[{"id": "bad_role", "tag": "阶段", "skill": "vod"}])
        with pytest.raises(HTTPException) as ei:
            update_market_scene(955001, body, user={"username": "tester", "id": 1})
        assert ei.value.status_code == 400
        assert "bad_role" in ei.value.detail["message"]

    def test_market_update_empty_nodes_skips_validation(self):
        from src.domains.mgmt.routes.scenes import _validate_scene_node_roles
        _validate_scene_node_roles([])


class TestNodeAgentRoleHelper:

    def test_id_first_tag_fallback(self):
        from src.domains.runtime.engine.engine_select import node_agent_role, node_matches_agent_role
        node = {"id": "vod", "tag": "准备工作"}
        assert node_agent_role(node) == "vod"
        assert node_matches_agent_role(node, "vod") is True
        assert node_matches_agent_role(node, "准备工作") is True

    def test_tag_only_legacy_node(self):
        from src.domains.runtime.engine.engine_select import node_agent_role, node_matches_agent_role
        node = {"tag": "sre"}
        assert node_agent_role(node) == "sre"
        assert node_matches_agent_role(node, "sre") is True

    def test_non_dict_and_empty_role(self):
        from src.domains.runtime.engine.engine_select import node_agent_role, node_matches_agent_role
        assert node_agent_role("not-a-node") == ""
        assert node_matches_agent_role({"id": "vod"}, "") is False
        assert node_matches_agent_role(None, "vod") is False


class TestApplySceneIdFirst:

    def test_apply_scene_agent_type_from_id_not_display_tag(self, monkeypatch):
        import src.domains.mgmt.pipeline_config as pc
        import src.domains.mgmt.routes.scenes as scenes_mod

        eng = _mk_engine("opencode-955ap", credential_id=_mk_cred("c-955ap"),
                         cap_tags=("vod",))
        _mk_scene("s955-apply", [
            {"id": "vod", "tag": "准备工作", "skill": "vod", "mode": "emit",
             "next": "done", "handoff": "complete", "engine_runtime_ids": [eng]}])

        monkeypatch.setattr(scenes_mod, "_resolve_repo_key", lambda r: "gitcode:955/repo")
        monkeypatch.setattr(pc, "get_pipeline_config", lambda sid, repo_key="": {
            "name": sid, "nodes": [{
                "id": "vod", "tag": "准备工作", "skill": "vod", "mode": "emit",
                "next": "done", "handoff": "complete",
                "engine_runtime_ids": [eng], "enabled": True}]})

        recorded = []

        import src.api.session_store as session_store
        monkeypatch.setattr(
            session_store, "upsert_agent_session",
            lambda **kw: recorded.append(kw))

        from src.domains.mgmt.routes.scenes import apply_scene, ApplySceneRequest
        result = apply_scene("955", "repo", ApplySceneRequest(scene_id="s955-apply"),
                             user={"username": "tester", "id": 1})
        assert result.get("updated", 0) >= 1
        assert recorded, "apply_scene should upsert agent session"
        assert all(r.get("agent_type") == "vod" for r in recorded), (
            f"agent_type 应取节点 id（vod），实际: {[r.get('agent_type') for r in recorded]}")
        assert not any(r.get("agent_type") == "准备工作" for r in recorded)
