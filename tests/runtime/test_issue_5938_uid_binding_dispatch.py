import datetime

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import engine_select as es


@pytest.fixture(autouse=True)
def _clean_tables(monkeypatch):
    monkeypatch.setenv("GRAPE_PIPELINE_MODE", "legacy")
    from src.domains.runtime.engine import repo_dispatch_policy as _policy
    _policy.clear_privacy_cache()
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
    _policy.clear_privacy_cache()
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
    from src.domains.mgmt.pipeline_config import create_custom_scene
    create_custom_scene(scene_id=scene_id, name=scene_id, description="",
                        repo_key=repo_key, nodes=[node])


class TestUidBindingDispatch:
    def test_explain_uid_binding_not_empty(self, public_repo_privacy):
        uid = "uid-5938-online"
        rid = _mk_engine("opencode-5938a", credential_id=_mk_cred("c-5938a"), uid=uid)
        _mk_scene("s5938-explain", "vod", ids=[], uids=[uid])
        out = es.explain_engine_selection(_REPO, "vod", scene_id="s5938-explain", user_id=1)
        assert out["binding_status"] == "bound"
        assert rid in out["bound_engine_ids"]
        assert out["pool_engine_ids"] not in ("", None)
        assert out["selected"] == rid
        assert any(c["runtime_id"] == rid for c in out["candidates"])

    def test_pick_engine_uid_binding(self, public_repo_privacy):
        uid = "uid-5938-pick"
        rid = _mk_engine("opencode-5938b", credential_id=_mk_cred("c-5938b"), uid=uid)
        _mk_scene("s5938-pick", "vod", ids=[], uids=[uid])
        assert es.pick_engine(_REPO, "vod", scene_id="s5938-pick", user_id=1) == rid

    def test_pool_uid_binding(self, public_repo_privacy):
        import json
        uid = "uid-5938-pool"
        rid = _mk_engine("opencode-5938c", credential_id=_mk_cred("c-5938c"), uid=uid)
        _mk_scene("s5938-pool", "vod", ids=[], uids=[uid])
        result = es.get_scene_pool_engine_ids("s5938-pool", "vod", repo_key=_REPO, user_id=1)
        assert result is not None and json.loads(result) == [rid]


class TestStagedFailureReason:
    def test_deregistered_uid(self, public_repo_privacy):
        _mk_scene("s5938-dereg", "vod", ids=[], uids=["uid-5938-missing"])
        diag = es.scene_binding_stage("s5938-dereg", "vod", repo_key=_REPO, user_id=1)
        assert diag["stage"] == "deregistered"
        reason = es.scene_dispatch_failure_reason("s5938-dereg", "vod", repo_key=_REPO, user_id=1)
        assert "已注销或不存在" in reason and "stage=deregistered" in reason

    def test_tag_filtered_uid(self, public_repo_privacy):
        uid = "uid-5938-tag"
        _mk_engine("opencode-5938d", credential_id=_mk_cred("c-5938d"), uid=uid, role_tag="coding")
        _mk_scene("s5938-tag", "vod", ids=[], uids=[uid])
        diag = es.scene_binding_stage("s5938-tag", "vod", repo_key=_REPO, user_id=1)
        assert diag["stage"] == "tag_filtered"
        reason = es.scene_dispatch_failure_reason("s5938-tag", "vod", repo_key=_REPO, user_id=1)
        assert "stage=tag_filtered" in reason and "能力标签" in reason

    def test_offline_uid_all_offline(self, public_repo_privacy):
        uid = "uid-5938-off"
        _mk_engine("opencode-5938e", credential_id=_mk_cred("c-5938e"), uid=uid, status="offline")
        _mk_scene("s5938-off", "vod", ids=[], uids=[uid])
        reason = es.scene_dispatch_failure_reason("s5938-off", "vod", repo_key=_REPO, user_id=1)
        assert "全部离线" in reason and "stage=all_offline" in reason

    def test_heartbeat_uid(self, public_repo_privacy):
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
    def test_personal_scene_binding_resolved(self, public_repo_privacy):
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
        from src.domains.mgmt.pipeline_config import get_scene_engine_binding
        b = get_scene_engine_binding("s5938-user", "vod", repo_key=_REPO, user_id=1)
        assert b["status"] == "bound" and b["engine_uids"] == [uid]
        assert es.pick_engine(_REPO, "vod", scene_id="s5938-user", user_id=1) == rid


class TestRepoKeyScope:
    def test_binding_prefixed_repo_key(self, public_repo_privacy):
        uid = "uid-5938-prefix"
        rid = _mk_engine("opencode-5938g", credential_id=_mk_cred("c-5938g"), uid=uid)
        _mk_scene("s5938-prefix", "vod", ids=[], uids=[uid])
        from src.domains.mgmt.pipeline_config import get_scene_engine_binding
        b = get_scene_engine_binding("s5938-prefix", "vod",
                                     repo_key="gitcode:" + _REPO, user_id=1)
        assert b["status"] == "bound" and b["engine_uids"] == [uid]
        assert es.pick_engine("gitcode:" + _REPO, "vod",
                              scene_id="s5938-prefix", user_id=1) == rid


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

    def test_personal_scene_offline_reaches_staged_reason(self, public_repo_privacy):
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
    def test_no_scene(self, public_repo_privacy):
        diag = es.scene_binding_stage("s5938-absent", "vod", repo_key=_REPO, user_id=1)
        assert diag["stage"] == "no_scene"

    def test_no_node(self, public_repo_privacy):
        _mk_scene("s5938-nonode", "coding", ids=[], uids=[])
        diag = es.scene_binding_stage("s5938-nonode", "vod", repo_key=_REPO, user_id=1)
        assert diag["stage"] == "no_node"
        reason = es.scene_dispatch_failure_reason("s5938-nonode", "vod",
                                                  repo_key=_REPO, user_id=1)
        assert "stage=no_node" in reason

    def test_unbound(self, public_repo_privacy):
        _mk_scene("s5938-unbound", "vod", ids=[], uids=[])
        diag = es.scene_binding_stage("s5938-unbound", "vod", repo_key=_REPO, user_id=1)
        assert diag["stage"] == "unbound"
        reason = es.scene_dispatch_failure_reason("s5938-unbound", "vod",
                                                  repo_key=_REPO, user_id=1)
        assert "stage=unbound" in reason

    def test_query_failed(self, monkeypatch, public_repo_privacy):
        _mk_scene("s5938-queryfail", "vod", ids=[], uids=[])

        def _boom(*_a, **_kw):
            raise RuntimeError("db down")

        monkeypatch.setattr("src.domains.mgmt.pipeline_config.get_scene_engine_binding", _boom)
        diag = es.scene_binding_stage("s5938-queryfail", "vod",
                                      repo_key=_REPO, user_id=1)
        assert diag["stage"] == "query_failed"
        reason = es.scene_dispatch_failure_reason("s5938-queryfail", "vod",
                                                  repo_key=_REPO, user_id=1)
        assert "stage=query_failed" in reason


