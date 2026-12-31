import datetime
import json
import uuid

import pytest

from src.kernel.session_manager import db, db_lock


REPO = "gitcode:i8521/repo"
SID = "i8521"


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM agent_type_runtime_pool WHERE agent_type LIKE 'i8521%'")
            c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_i8521%'")
            c.execute("DELETE FROM agent_runtimes WHERE name LIKE 'i8521-%'")
            c.execute("DELETE FROM engine_capabilities WHERE runtime_id NOT IN "
                      "(SELECT id FROM agent_runtimes)")
            c.execute("DELETE FROM runtime_credentials WHERE name LIKE 'i8521-%'")
            c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id LIKE 'i8521%'")
            c.execute("DELETE FROM scene_market WHERE name LIKE 'i8521%'")
            c.execute("DELETE FROM user_repos WHERE repo_key IN (?, ?)",
                      (REPO, "i8521/repo"))
            c.execute("DELETE FROM managed_repos WHERE repo_key IN (?, ?)",
                      (REPO, "i8521/repo"))
        except Exception:
            pass
        db.commit()


@pytest.fixture(autouse=True)
def _reset():
    _clean()
    yield
    _clean()


def _mk_cred():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials "
            "(token_hash, name, device_name, scope, owner_id, owner_name, status) "
            "VALUES (?,?,?,'global','','tester','active')",
            ("h" + uuid.uuid4().hex, "i8521-cred-" + uuid.uuid4().hex[:6],
             "i8521-dev"))
        cid = c.lastrowid
        db.commit()
        return cid


def _mk_engine(broadcast=1, *, tag="coding", uid=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes "
            "(name, display_name, credential_id, status, healthy, installed, "
            "last_seen_at, scope, owner_id, engine_uid, broadcast_enabled) "
            "VALUES (?,?,?, 'online', 1, 1, ?, 'global', '', ?, ?)",
            ("i8521-eng-" + uuid.uuid4().hex[:6],
             "i8521-eng", _mk_cred(), _now(), uid, broadcast))
        rid = c.lastrowid
        c.execute(
            "INSERT OR IGNORE INTO engine_capabilities (runtime_id, tag, enabled) "
            "VALUES (?, ?, 1)", (rid, tag))
        db.commit()
        return rid


def _mk_scene(scene_id, engine_ids, uids=None, repo_key="i8521/repo"):
    node = {"id": "coding", "tag": "coding", "skill": "test-skill",
            "mode": "emit", "next": "done", "handoff": "complete"}
    if engine_ids is not None:
        node["engine_runtime_ids"] = engine_ids
    if uids is not None:
        node["engine_runtime_uids"] = uids
    from src.domains.mgmt.pipeline_config import create_custom_scene
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR IGNORE INTO user_repos (user_id, repo_key, owner, name, is_join) "
                  "VALUES (1, ?, 'i8521', 'repo', 1)", (REPO,))
        db.commit()
    create_custom_scene(scene_id=scene_id, name=scene_id, description="",
                        repo_key=repo_key, nodes=[node])


class TestSceneWriteAdmission:
    def test_create_rejects_broadcast_disabled_id(self):
        from fastapi import HTTPException
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        rid = _mk_engine(broadcast=0)
        nodes = [{"id": "coding", "tag": "coding", "engine_runtime_ids": [rid]}]
        with pytest.raises(HTTPException) as ei:
            _validate_scene_engine_ids(nodes, REPO)
        assert ei.value.status_code == 400
        assert str(rid) in ei.value.detail["message"]
        assert "broadcast_enabled=0" in ei.value.detail["message"]

    def test_create_rejects_broadcast_disabled_uid(self):
        from fastapi import HTTPException
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        uid = str(uuid.uuid4())
        rid = _mk_engine(broadcast=0, uid=uid)
        nodes = [{"id": "coding", "tag": "coding", "engine_runtime_uids": [uid]}]
        with pytest.raises(HTTPException) as ei:
            _validate_scene_engine_ids(nodes, REPO)
        assert ei.value.status_code == 400
        assert str(rid) in ei.value.detail["message"]

    def test_enabled_and_legacy_null_are_admitted(self):
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        rid_on = _mk_engine(broadcast=1)
        rid_null = _mk_engine(broadcast="")
        _validate_scene_engine_ids(
            [{"id": "coding", "tag": "coding", "engine_runtime_ids": [rid_on, rid_null]}],
            REPO)

    def test_existing_historical_disabled_member_warns_but_saves(self):
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        rid = _mk_engine(broadcast=0)
        nodes = [{"id": "coding", "tag": "coding", "engine_runtime_ids": [rid]}]
        _validate_scene_engine_ids(nodes, REPO, existing_nodes=nodes)

    def test_existing_historical_disabled_member_with_legacy_uid_in_ids_warns_but_saves(self):
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        uid = str(uuid.uuid4())
        rid = _mk_engine(broadcast=0, uid=uid)
        existing = [{"id": "coding", "tag": "coding", "engine_runtime_ids": [uid]}]
        nodes = [{"id": "coding", "tag": "coding",
                  "engine_runtime_ids": [uid]}]
        _validate_scene_engine_ids(nodes, REPO, existing_nodes=existing)
        assert rid

    def test_existing_historical_members_resolved_in_one_uid_batch(self, monkeypatch):
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        uid1, uid2 = str(uuid.uuid4()), str(uuid.uuid4())
        rid1 = _mk_engine(broadcast=0, uid=uid1)
        rid2 = _mk_engine(broadcast=0, uid=uid2)
        existing = [
            {"id": "coding", "tag": "coding",
             "engine_runtime_ids": [uid1, uid2]},
        ]
        class _NoPerUidLookup:
            def __call__(self, *_a, **_k):
                raise AssertionError("per-uid lookup must not be called")
        monkeypatch.setattr("src.domains.mgmt.user.db.get_runtime_id_by_engine_uid",
                            _NoPerUidLookup())
        nodes = [{"id": "coding", "tag": "coding",
                  "engine_runtime_ids": [rid1, rid2]}]
        _validate_scene_engine_ids(nodes, REPO, existing_nodes=existing)

    def test_existing_scene_rejects_newly_added_disabled_member(self):
        from fastapi import HTTPException
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        rid_old = _mk_engine(broadcast=1)
        rid_new = _mk_engine(broadcast=0)
        existing = [{"id": "coding", "tag": "coding", "engine_runtime_ids": [rid_old]}]
        nodes = [{"id": "coding", "tag": "coding",
                  "engine_runtime_ids": [rid_old, rid_new]}]
        with pytest.raises(HTTPException) as ei:
            _validate_scene_engine_ids(nodes, REPO, existing_nodes=existing)
        assert ei.value.status_code == 400
        assert str(rid_new) in ei.value.detail["message"]


class TestAgentPoolAdmission:
    def test_set_agent_pool_rejects_disabled_and_keeps_old_members(self):
        from src.domains.runtime.engine import service as svc
        rid_on = _mk_engine(broadcast=1)
        rid_off = _mk_engine(broadcast=0)
        agent = "i8521-pool"
        svc.set_agent_pool(agent, [rid_on])
        with pytest.raises(Exception) as ei:
            svc.set_agent_pool(agent, [rid_on, rid_off])
        assert str(rid_off) in str(ei.value)
        with db_lock:
            c = db.cursor()
            c.execute("SELECT runtime_id FROM agent_type_runtime_pool "
                      "WHERE agent_type=? ORDER BY runtime_id", (agent,))
            ids = [r[0] for r in c.fetchall()]
        assert ids == [rid_on]

    def test_set_agent_pool_accepts_enabled_members(self):
        from src.domains.runtime.engine import service as svc
        rid_on = _mk_engine(broadcast=1)
        agent = "i8521-pool-ok"
        svc.set_agent_pool(agent, [rid_on])
        pool = svc.get_agent_pool(agent)
        assert [p["runtime_id"] for p in pool] == [rid_on]
        assert pool[0]["broadcast_admissible"] is True

    def test_get_agent_pool_marks_historical_disabled_members(self):
        from src.domains.runtime.engine import service as svc
        rid_on = _mk_engine(broadcast=1)
        rid_off = _mk_engine(broadcast=0)
        agent = "i8521-pool-hist"
        with db_lock:
            c = db.cursor()
            for rid in (rid_on, rid_off):
                c.execute(
                    "INSERT OR IGNORE INTO agent_type_runtime_pool "
                    "(agent_type, runtime_id, weight, priority) VALUES (?,?,1,5)",
                    (agent, rid))
            db.commit()
        pool = svc.get_agent_pool(agent)
        by_id = {p["runtime_id"]: p for p in pool}
        assert by_id[rid_on]["broadcast_admissible"] is True
        assert by_id[rid_off]["broadcast_admissible"] is False
        assert by_id[rid_off]["broadcast_disabled"] is True


class TestReadSideMarkers:
    def test_pool_marks_disabled_members_and_dispatch_isolation_holds(self):
        from src.domains.runtime.engine import engine_select as es
        rid_on = _mk_engine(broadcast=1)
        rid_off = _mk_engine(broadcast=0)
        _mk_scene("i8521-mixed", [rid_on, rid_off])
        src = {}
        pool = es.get_scene_pool_engine_ids(
            "i8521-mixed", "coding", repo_key="i8521/repo", user_id=1, source_out=src)
        assert json.loads(pool) == [rid_on]
        marked = src.get("broadcast_disabled_members") or []
        assert [m["runtime_id"] for m in marked] == [rid_off]
        assert marked[0]["reason"] == "broadcast_disabled"

    def test_scene_binding_exposes_disabled_members(self):
        from src.domains.mgmt.pipeline_config import get_scene_engine_binding
        rid_on = _mk_engine(broadcast=1)
        rid_off = _mk_engine(broadcast=0)
        _mk_scene("i8521-binding", [rid_on, rid_off])
        binding = get_scene_engine_binding("i8521-binding", "coding",
                                           repo_key=REPO, user_id=1,
                                           include_broadcast_marks=True)
        assert binding["engine_ids"] == [rid_on, rid_off]
        marked = binding.get("broadcast_disabled_members") or []
        assert [m["runtime_id"] for m in marked] == [rid_off]

    def test_scene_binding_default_skips_broadcast_mark_queries(self, monkeypatch):
        from src.domains.mgmt.pipeline_config import get_scene_engine_binding
        from src.domains.runtime import public as runtime_public
        rid_on = _mk_engine(broadcast=1)
        _mk_scene("i8521-binding-off", [rid_on])
        def _boom(*_a, **_k):
            raise AssertionError("broadcast marks queried on default binding path")
        monkeypatch.setattr(runtime_public, "runtime_broadcast_member_marks", _boom)
        binding = get_scene_engine_binding("i8521-binding-off", "coding",
                                           repo_key=REPO, user_id=1)
        assert binding["engine_ids"] == [rid_on]
        assert binding["broadcast_disabled_members"] == []

    def test_selector_preview_reports_broadcast_disabled(self):
        from src.domains.mgmt.routes.scenes import (
            EngineSelectorPreviewBody, engine_selector_preview,
        )
        from src.domains.runtime.engine.agent_tags import sync_derived_agent_tags
        rid_off = _mk_engine(broadcast=0, tag="coding")
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT name, scope, scene_tags FROM agent_runtimes WHERE id=?",
                (rid_off,)).fetchone()
            sync_derived_agent_tags(c, rid_off, row[0] or "", row[1] or "global",
                                    row[2] or '["default"]')
            db.commit()
        out = engine_selector_preview(
            EngineSelectorPreviewBody(tags=["scope:global"], agent_type="coding",
                                      repo=REPO),
            user={"id": 1})
        entry = out["engines"].get(str(rid_off))
        assert entry is not None
        assert entry["hit"] is False and entry["reason"] == "broadcast_disabled"

    def test_selector_save_warns_without_blocking(self):
        from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids
        _mk_engine(broadcast=0, tag="coding")
        nodes = [{"id": "coding", "tag": "coding",
                  "engine_selector": {"tags": ["scope:global"]}}]
        _validate_scene_engine_ids(nodes, REPO)


class TestRouteLevelAdmission:
    def test_create_scene_route_rejects_disabled_and_does_not_persist(self):
        from fastapi import HTTPException
        from src.domains.mgmt.routes.scenes import (
            create_scene, CreateSceneRequest, SceneNodeInput,
        )
        from src.domains.mgmt.pipeline_config import _query_scene_by_id
        rid_off = _mk_engine(broadcast=0)
        scene_id = "i8521-create-route"
        body = CreateSceneRequest(
            scene_id=scene_id, name="i8521 create",
            nodes=[SceneNodeInput(id="coding", tag="coding", skill="i8521-skill",
                                  engine_runtime_ids=[rid_off])])
        with pytest.raises(HTTPException) as ei:
            create_scene(body, user={"auth_type": "session_token"},
                         repo="i8521/repo")
        assert ei.value.status_code == 400
        assert str(rid_off) in ei.value.detail["message"]
        assert _query_scene_by_id(scene_id, repo_key=REPO) is None

    def test_update_scene_route_rejects_new_disabled_and_keeps_scene(self):
        from fastapi import HTTPException
        from src.domains.mgmt.routes.scenes import (
            update_scene, UpdateSceneRequest, SceneNodeInput,
        )
        from src.domains.mgmt.pipeline_config import _query_scene_by_id
        rid_on = _mk_engine(broadcast=1)
        rid_off = _mk_engine(broadcast=0)
        scene_id = "i8521-update-route"
        _mk_scene(scene_id, [rid_on], repo_key=REPO)
        body = UpdateSceneRequest(
            nodes=[SceneNodeInput(id="coding", tag="coding", skill="test-skill",
                                  engine_runtime_ids=[rid_on, rid_off])])
        with pytest.raises(HTTPException) as ei:
            update_scene(scene_id, body, user={"auth_type": "session_token"},
                         repo="i8521/repo")
        assert ei.value.status_code == 400
        assert str(rid_off) in ei.value.detail["message"]
        stored = _query_scene_by_id(scene_id, repo_key=REPO)
        assert stored is not None
        assert stored["nodes"][0]["engine_runtime_ids"] == [rid_on]

    def test_agent_batch_write_route_rejects_disabled_and_keeps_scene(self):
        import asyncio
        from fastapi import HTTPException
        from src.domains.mgmt.routes.agents import update_agent_config, AgentConfig
        from src.domains.mgmt.pipeline_config import _query_scene_by_id
        uid = str(uuid.uuid4())
        rid_off = _mk_engine(broadcast=0, uid=uid)
        scene_id = "i8521-agent-route"
        _mk_scene(scene_id, None, repo_key=REPO)
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR IGNORE INTO managed_repos "
                "(repo_key, repo_owner, repo_name, full_name, dev_scene) "
                "VALUES (?, 'i8521', 'repo', 'i8521/repo', ?)",
                (REPO, scene_id))
            db.commit()
        with pytest.raises(HTTPException) as ei:
            asyncio.run(update_agent_config(
                "coding", "i8521", "repo", AgentConfig(backends=[uid]),
                user={"auth_type": "session_token", "id": 1}))
        assert ei.value.status_code == 400
        assert str(rid_off) in ei.value.detail["message"]
        stored = _query_scene_by_id(scene_id, repo_key=REPO)
        assert stored is not None
        assert not (stored["nodes"][0].get("engine_runtime_ids") or [])


class TestBroadcastPolicySafety:
    def test_unparseable_broadcast_value_is_not_admitted(self):
        from src.domains.runtime.engine.broadcast_policy import (
            broadcast_enabled_value, broadcast_member_admissible,
        )
        assert broadcast_enabled_value("not-a-number") is False
        ok, reason = broadcast_member_admissible(
            runtime_id=1, name="e", broadcast_enabled="not-a-number")
        assert ok is False and "broadcast_enabled=0" in reason

    def test_broadcast_mark_query_error_propagates(self, monkeypatch):
        from src.domains.runtime import public as runtime_public
        class _BadCursor:
            def __enter__(self):
                return self
            def __exit__(self, *_a):
                return False
            def execute(self, *_a, **_k):
                raise RuntimeError("db timeout")
        monkeypatch.setattr(runtime_public, "_any_cursor", lambda: _BadCursor())
        with pytest.raises(RuntimeError):
            runtime_public.runtime_broadcast_member_marks([1])
