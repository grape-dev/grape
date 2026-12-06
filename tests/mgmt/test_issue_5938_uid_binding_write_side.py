"""Issue #5938 mgmt 侧用例：场景引擎绑定写侧校验（从 tests/runtime 拆出，MR !3073 B4）。

迁自 tests/runtime/test_issue_5938_uid_binding_dispatch.py（用例内容不动）：
- 写侧 org_id 语义：跨组织绑定 400，global（org_id 空）放行（ids / uids 两轨）；
- 个人场景 user scope 归属判定（scene_exists_in_repo）；
- 引擎状态回显 uid 优先（_scene_engine_status）。
"""
import datetime

import pytest

from src.kernel.session_manager import db, db_lock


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
               installed=1, scope="global", owner_id="", org_id=0, role_tag="all",
               repo_key="gitcode:grape-dev/grape-test-5938"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, status, healthy, "
            "installed, last_seen_at, scope, owner_id, engine_uid, org_id, repo_key) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (name, name, credential_id, status, healthy, installed, _now(), scope,
             owner_id, uid, org_id, repo_key))
        rid = c.lastrowid
        c.execute(
            "INSERT OR IGNORE INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?, ?, 1)",
            (rid, role_tag))
        db.commit()
        return rid


def _mk_personal_scene(scene_id, agent_type, *, ids=None, uids=None):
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


class TestPersonalSceneScope:
    def test_personal_scene_exists_with_user_scope(self):
        from src.domains.mgmt.pipeline_config import scene_exists_in_repo
        _mk_personal_scene("s5938-user-exist", "vod", ids=[], uids=[])
        assert scene_exists_in_repo("s5938-user-exist", _REPO, user_id=1) is True
        assert scene_exists_in_repo("s5938-user-exist", _REPO, user_id=0) is False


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
