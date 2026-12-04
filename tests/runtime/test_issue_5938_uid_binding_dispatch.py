"""Issue #5938：场景 uid 绑定在线却报「全部离线」回归测试。

覆盖：
1. D11 升格后（ids 清空、uids 为权威）explain 的 bound/pool/selected 非空且解析出 runtime_id；
2. pick_engine 对 uid 绑定节点可选到健康引擎；
3. 失败文案按阶段（deregistered/tag_filtered/heartbeat/all_offline）输出；
4. get_scene_engine_binding 对带平台前缀的 repo_key 归一容错；
5. 写侧 org_id 语义：跨组织绑定 400，global（org_id 空）放行。
"""
import datetime

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import engine_select as es


@pytest.fixture(autouse=True)
def _clean_tables(monkeypatch):
    monkeypatch.setenv("GRAPE_PIPELINE_MODE", "legacy")
    _repo_like = ("%5938%",)
    with db_lock:
        c = db.cursor()
        for t in ("agent_tasks", "events", "devops_agent_session", "agent_runtimes",
                  "runtime_credentials", "devops_pipeline_scene", "engine_capabilities",
                  "task_messages", "scene_market"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key LIKE ?", _repo_like)
            except Exception:
                pass
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        for t in ("agent_tasks", "events", "devops_agent_session", "agent_runtimes",
                  "runtime_credentials", "devops_pipeline_scene", "engine_capabilities",
                  "task_messages", "scene_market"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key LIKE ?", _repo_like)
            except Exception:
                pass
        db.commit()


_REPO = "owner/5938-repo"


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


def _mk_engine(name, *, credential_id, uid=None, status="online", healthy=1,
               installed=1, scope="global", owner_id="", org_id=0, role_tag="all"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, status, healthy, "
            "installed, last_seen_at, scope, owner_id, engine_uid, org_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (name, name, credential_id, status, healthy, installed, _now(), scope,
             owner_id, uid, org_id))
        rid = c.lastrowid
        c.execute(
            "INSERT OR IGNORE INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?, ?, 1)",
            (rid, role_tag))
        db.commit()
        return rid


def _mk_scene(scene_id, agent_type, *, ids=None, uids=None, repo_key=_REPO):
    node = {"id": agent_type, "tag": agent_type, "skill": "test-skill",
            "mode": "emit", "next": "done", "handoff": "complete"}
    if ids is not None:
        node["engine_runtime_ids"] = ids
    if uids is not None:
        node["engine_runtime_uids"] = uids
    from src.api.pipeline_config import create_custom_scene
    create_custom_scene(scene_id=scene_id, name=scene_id, description="",
                        repo_key=repo_key, nodes=[node])


class TestUidBindingDispatch:
    def test_explain_uid_binding_not_empty(self):
        uid = "uid-5938-online"
        rid = _mk_engine("opencode-5938a", credential_id=_mk_cred("c-5938a"), uid=uid)
        _mk_scene("s5938-explain", "vod", ids=[], uids=[uid])
        out = es.explain_engine_selection(_REPO, "vod", scene_id="s5938-explain", user_id=1)
        assert out["binding_status"] == "bound"
        assert rid in out["bound_engine_ids"]
        assert out["pool_engine_ids"] not in ("", None)
        assert out["selected"] == rid
        assert any(c["runtime_id"] == rid for c in out["candidates"])

    def test_pick_engine_uid_binding(self):
        uid = "uid-5938-pick"
        rid = _mk_engine("opencode-5938b", credential_id=_mk_cred("c-5938b"), uid=uid)
        _mk_scene("s5938-pick", "vod", ids=[], uids=[uid])
        assert es.pick_engine(_REPO, "vod", scene_id="s5938-pick", user_id=1) == rid

    def test_pool_uid_binding(self):
        import json
        uid = "uid-5938-pool"
        rid = _mk_engine("opencode-5938c", credential_id=_mk_cred("c-5938c"), uid=uid)
        _mk_scene("s5938-pool", "vod", ids=[], uids=[uid])
        result = es.get_scene_pool_engine_ids("s5938-pool", "vod", repo_key=_REPO, user_id=1)
        assert result is not None and json.loads(result) == [rid]


class TestStagedFailureReason:
    def test_deregistered_uid(self):
        _mk_scene("s5938-dereg", "vod", ids=[], uids=["uid-5938-missing"])
        diag = es.scene_binding_stage("s5938-dereg", "vod", repo_key=_REPO, user_id=1)
        assert diag["stage"] == "deregistered"
        reason = es.scene_dispatch_failure_reason("s5938-dereg", "vod", repo_key=_REPO, user_id=1)
        assert "已注销或不存在" in reason and "stage=deregistered" in reason

    def test_tag_filtered_uid(self):
        uid = "uid-5938-tag"
        _mk_engine("opencode-5938d", credential_id=_mk_cred("c-5938d"), uid=uid, role_tag="coding")
        _mk_scene("s5938-tag", "vod", ids=[], uids=[uid])
        diag = es.scene_binding_stage("s5938-tag", "vod", repo_key=_REPO, user_id=1)
        assert diag["stage"] == "tag_filtered"
        reason = es.scene_dispatch_failure_reason("s5938-tag", "vod", repo_key=_REPO, user_id=1)
        assert "stage=tag_filtered" in reason and "能力标签" in reason

    def test_offline_uid_all_offline(self):
        uid = "uid-5938-off"
        _mk_engine("opencode-5938e", credential_id=_mk_cred("c-5938e"), uid=uid, status="offline")
        _mk_scene("s5938-off", "vod", ids=[], uids=[uid])
        reason = es.scene_dispatch_failure_reason("s5938-off", "vod", repo_key=_REPO, user_id=1)
        assert "全部离线" in reason and "stage=all_offline" in reason

    def test_heartbeat_uid(self):
        uid = "uid-5938-hb"
        old = (datetime.datetime.now(datetime.timezone.utc)
               - datetime.timedelta(seconds=1000)).isoformat()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO agent_runtimes (name, display_name, credential_id, status, healthy, "
                "installed, last_seen_at, scope, owner_id, engine_uid) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("opencode-5938f", "opencode-5938f", _mk_cred("c-5938f"), "online", 1, 1,
                 old, "global", "", uid))
            rid = c.lastrowid
            c.execute("INSERT OR IGNORE INTO engine_capabilities (runtime_id, tag, enabled) "
                      "VALUES (?, 'all', 1)", (rid,))
            db.commit()
        _mk_scene("s5938-hb", "vod", ids=[], uids=[uid])
        reason = es.scene_dispatch_failure_reason("s5938-hb", "vod", repo_key=_REPO, user_id=1)
        assert "stage=heartbeat" in reason and "全部离线" in reason


class TestUserSceneScope:
    def test_personal_scene_binding_resolved(self):
        import json
        uid = "uid-5938-user"
        rid = _mk_engine("opencode-5938u", credential_id=_mk_cred("c-5938u"), uid=uid)
        node = {"id": "vod", "tag": "vod", "skill": "x",
                "engine_runtime_ids": [], "engine_runtime_uids": [uid]}
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO scene_market (name, display_name, nodes_json, source, "
                      "source_user_id, is_active, scope) VALUES (?,?,?,?,?,1,'user')",
                      ("s5938-user", "s5938-user", json.dumps([node]), "user", 1))
            db.commit()
        from src.api.pipeline_config import get_scene_engine_binding
        b = get_scene_engine_binding("s5938-user", "vod", repo_key=_REPO, user_id=1)
        assert b["status"] == "bound" and b["engine_uids"] == [uid]
        assert es.pick_engine(_REPO, "vod", scene_id="s5938-user", user_id=1) == rid


class TestRepoKeyScope:
    def test_binding_prefixed_repo_key(self):
        uid = "uid-5938-prefix"
        rid = _mk_engine("opencode-5938g", credential_id=_mk_cred("c-5938g"), uid=uid)
        _mk_scene("s5938-prefix", "vod", ids=[], uids=[uid])
        from src.api.pipeline_config import get_scene_engine_binding
        b = get_scene_engine_binding("s5938-prefix", "vod",
                                     repo_key="gitcode:" + _REPO, user_id=1)
        assert b["status"] == "bound" and b["engine_uids"] == [uid]
        assert es.pick_engine("gitcode:" + _REPO, "vod",
                              scene_id="s5938-prefix", user_id=1) == rid


class TestOrgBindingWriteSide:
    def test_cross_org_binding_rejected(self):
        from fastapi import HTTPException
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        rid = _mk_engine("opencode-5938h", credential_id=_mk_cred("c-5938h"), org_id=199)
        with db_lock:
            c = db.cursor()
            c.execute("INSERT OR IGNORE INTO organization (id, name, slug, is_personal) "
                      "VALUES (199,'orgA','orga',0)")
            c.execute("INSERT OR IGNORE INTO organization (id, name, slug, is_personal) "
                      "VALUES (200,'orgB','orgb',0)")
            db.commit()
        nodes = [{"id": "vod", "tag": "vod", "engine_runtime_ids": [rid]}]
        with pytest.raises(HTTPException) as ei:
            _validate_scene_engine_ids(nodes, _REPO, "", "200")
        assert ei.value.status_code == 400
        assert "不属于当前组织" in ei.value.detail["message"]
        # 同组织放行
        _validate_scene_engine_ids(nodes, _REPO, "", "199")

    def test_global_engine_shared_across_org(self):
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        rid = _mk_engine("opencode-5938i", credential_id=_mk_cred("c-5938i"), org_id=0)
        nodes = [{"id": "vod", "tag": "vod", "engine_runtime_ids": [rid]}]
        _validate_scene_engine_ids(nodes, _REPO, "", "200")

class TestPersonalSceneFailureStage:
    def _mk_personal_scene(self, scene_id, agent_type, *, ids=None, uids=None):
        import json
        node = {"id": agent_type, "tag": agent_type, "skill": "x"}
        if ids is not None:
            node["engine_runtime_ids"] = ids
        if uids is not None:
            node["engine_runtime_uids"] = uids
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO scene_market (name, display_name, nodes_json, source, "
                      "source_user_id, is_active, scope) VALUES (?,?,?,?,?,1,'user')",
                      (scene_id, scene_id, json.dumps([node]), "user", 1))
            db.commit()

    def test_personal_scene_exists_with_user_scope(self):
        from src.domains.mgmt.pipeline_config import scene_exists_in_repo
        self._mk_personal_scene("s5938-user-exist", "vod", ids=[], uids=[])
        assert scene_exists_in_repo("s5938-user-exist", _REPO, user_id=1) is True
        assert scene_exists_in_repo("s5938-user-exist", _REPO, user_id=0) is False

    def test_personal_scene_offline_reaches_staged_reason(self):
        from src.domains.runtime.engine.engine_select import POOL_SOURCE_SCENE_MISSING
        uid = "uid-5938-user-off"
        _mk_engine("opencode-5938uj", credential_id=_mk_cred("c-5938uj"),
                   uid=uid, status="offline")
        self._mk_personal_scene("s5938-user-off", "vod", ids=[], uids=[uid])
        _src = {}
        pool = es.get_scene_pool_engine_ids("s5938-user-off", "vod",
                                            repo_key=_REPO, user_id=1, source_out=_src)
        assert pool is None
        assert _src.get("pool_engine_source") != POOL_SOURCE_SCENE_MISSING
        reason = es.scene_dispatch_failure_reason("s5938-user-off", "vod",
                                                  repo_key=_REPO, user_id=1)
        assert "stage=all_offline" in reason
        assert "no_scene" not in reason


class TestStageDiagnosisFourStates:
    def test_no_scene(self):
        diag = es.scene_binding_stage("s5938-absent", "vod", repo_key=_REPO, user_id=1)
        assert diag["stage"] == "no_scene"

    def test_no_node(self):
        _mk_scene("s5938-nonode", "coding", ids=[], uids=[])
        diag = es.scene_binding_stage("s5938-nonode", "vod", repo_key=_REPO, user_id=1)
        assert diag["stage"] == "no_node"
        reason = es.scene_dispatch_failure_reason("s5938-nonode", "vod",
                                                  repo_key=_REPO, user_id=1)
        assert "stage=no_node" in reason

    def test_unbound(self):
        _mk_scene("s5938-unbound", "vod", ids=[], uids=[])
        diag = es.scene_binding_stage("s5938-unbound", "vod", repo_key=_REPO, user_id=1)
        assert diag["stage"] == "unbound"
        reason = es.scene_dispatch_failure_reason("s5938-unbound", "vod",
                                                  repo_key=_REPO, user_id=1)
        assert "stage=unbound" in reason

    def test_query_failed(self, monkeypatch):
        _mk_scene("s5938-queryfail", "vod", ids=[], uids=[])

        def _boom(*_a, **_kw):
            raise RuntimeError("db down")

        monkeypatch.setattr("src.api.pipeline_config.get_scene_engine_binding", _boom)
        diag = es.scene_binding_stage("s5938-queryfail", "vod",
                                      repo_key=_REPO, user_id=1)
        assert diag["stage"] == "query_failed"
        reason = es.scene_dispatch_failure_reason("s5938-queryfail", "vod",
                                                  repo_key=_REPO, user_id=1)
        assert "stage=query_failed" in reason


class TestEngineStatusUidPriority:
    def test_status_prefers_uids_over_ids(self):
        from src.domains.mgmt.routes.scenes import _scene_engine_status
        uid = "uid-5938-status"
        rid_uid = _mk_engine("opencode-5938sk1", credential_id=_mk_cred("c-5938sk1"), uid=uid)
        rid_id = _mk_engine("opencode-5938sk2", credential_id=_mk_cred("c-5938sk2"))
        nodes = [{"id": "vod", "tag": "vod", "enabled": True,
                  "engine_runtime_ids": [rid_id], "engine_runtime_uids": [uid]}]
        out = _scene_engine_status("s5938-status", nodes, repo_key=_REPO, user_id=1)
        assert [e["id"] for e in out["engines"]] == [rid_uid]


class TestOrgBindingWriteSideUid:
    def test_cross_org_uid_binding_rejected(self):
        from fastapi import HTTPException
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        uid = "11111111-1111-5111-8111-111111111111"
        _mk_engine("opencode-5938uid", credential_id=_mk_cred("c-5938uid"),
                   uid=uid, org_id=199)
        with db_lock:
            c = db.cursor()
            c.execute("INSERT OR IGNORE INTO organization (id, name, slug, is_personal) "
                      "VALUES (199,'orgA','orga',0)")
            c.execute("INSERT OR IGNORE INTO organization (id, name, slug, is_personal) "
                      "VALUES (200,'orgB','orgb',0)")
            db.commit()
        nodes = [{"id": "vod", "tag": "vod", "engine_runtime_uids": [uid]}]
        with pytest.raises(HTTPException) as ei:
            _validate_scene_engine_ids(nodes, _REPO, "", "200")
        assert ei.value.status_code == 400
        assert "不属于当前组织" in ei.value.detail["message"]
        _validate_scene_engine_ids(nodes, _REPO, "", "199")
