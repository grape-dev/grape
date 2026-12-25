import pytest
from fastapi.testclient import TestClient

from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.routes.autopilot import _validate_engine_runtime_ids


def _mk_cred(name, scope="global", owner_id="", owner_name="alice", repo_key="", status="active"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_id, owner_name, status, repo_key) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("h_" + name, name, "dev-" + name, scope, owner_id, owner_name, status, repo_key))
        cid = c.lastrowid
        db.commit()
        return cid


def _mk_engine(name, cid, scope="global", owner_id=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, status, healthy, installed, "
            "last_seen_at, scope, owner_id) VALUES (?,?,?,?,?,?,?,?,?)",
            (name, name, cid, "online", 1, 1,
             "2026-01-01T00:00:00+00:00", scope, owner_id))
        rid = c.lastrowid
        db.commit()
        return rid


def _seed_engines(prefix="i486"):
    cid_global = _mk_cred(f"{prefix}_glob", scope="global")
    rid_global = _mk_engine(f"{prefix}_glob_rt", cid_global, scope="global")
    cid_own = _mk_cred(f"{prefix}_own", scope="user", owner_name="alice")
    rid_own = _mk_engine(f"{prefix}_own_rt", cid_own, scope="user")
    cid_repoa = _mk_cred(f"{prefix}_repoa", scope="repo",
                         owner_id="gitcode:alice/repo-a", owner_name="alice",
                         repo_key="gitcode:alice/repo-a")
    rid_repoa = _mk_engine(f"{prefix}_repoa_rt", cid_repoa, scope="repo",
                           owner_id="gitcode:alice/repo-a")
    cid_repob = _mk_cred(f"{prefix}_repob", scope="repo",
                         owner_id="gitcode:bob/repo-b", owner_name="bob",
                         repo_key="gitcode:bob/repo-b")
    rid_repob = _mk_engine(f"{prefix}_repob_rt", cid_repob, scope="repo",
                           owner_id="gitcode:bob/repo-b")
    cid_bob = _mk_cred(f"{prefix}_bob", scope="user", owner_name="bob")
    rid_bob = _mk_engine(f"{prefix}_bob_rt", cid_bob, scope="user")
    cid_revoked = _mk_cred(f"{prefix}_rev", scope="repo",
                           owner_id="gitcode:alice/repo-a", owner_name="alice",
                           repo_key="gitcode:alice/repo-a", status="revoked")
    rid_revoked = _mk_engine(f"{prefix}_rev_rt", cid_revoked, scope="repo",
                             owner_id="gitcode:alice/repo-a")
    return {
        "global": rid_global, "own": rid_own, "repo_a": rid_repoa,
        "repo_b": rid_repob, "bob_user": rid_bob, "revoked": rid_revoked,
    }


@pytest.fixture(autouse=True)
def _clean_tables():
    _p = "i486_%"
    _clean_sql = [
        "DELETE FROM agent_runtimes WHERE name LIKE ? OR credential_id IN "
        "(SELECT id FROM runtime_credentials WHERE name LIKE ?)",
        "DELETE FROM runtime_credentials WHERE name LIKE ?",
        "DELETE FROM autopilot_tasks WHERE name LIKE 'i486_task_%'",
        "DELETE FROM autopilot_executions WHERE task_id NOT IN (SELECT id FROM autopilot_tasks)",
    ]
    with db_lock:
        c = db.cursor()
        for sql in _clean_sql:
            c.execute(sql, (_p,) * sql.count("?"))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        for sql in _clean_sql:
            c.execute(sql, (_p,) * sql.count("?"))
        db.commit()


@pytest.fixture
def api_client():
    from src.api.deps import get_current_user
    from src.api.main import app
    app.dependency_overrides[get_current_user] = lambda: {
        "id": 0, "username": "alice", "auth_type": "session_token"}
    try:
        with TestClient(app) as cli:
            yield cli
    finally:
        app.dependency_overrides.pop(get_current_user, None)


class TestValidateEngineRuntimeIds:

    def test_global_user_and_current_repo_engines_allowed(self):
        rids = _seed_engines()
        user = {"id": 0, "username": "alice"}
        _validate_engine_runtime_ids(user, "gitcode:alice/repo-a",
                                     [rids["global"], rids["own"], rids["repo_a"]])

    def test_other_repo_engine_rejected(self):
        from fastapi import HTTPException
        rids = _seed_engines()
        user = {"id": 0, "username": "alice"}
        with pytest.raises(HTTPException) as ei:
            _validate_engine_runtime_ids(user, "gitcode:alice/repo-a", [rids["repo_b"]])
        assert ei.value.status_code == 400
        assert str(rids["repo_b"]) in ei.value.detail["message"]

    def test_other_user_personal_engine_rejected(self):
        from fastapi import HTTPException
        rids = _seed_engines()
        user = {"id": 0, "username": "alice"}
        with pytest.raises(HTTPException) as ei:
            _validate_engine_runtime_ids(user, "gitcode:alice/repo-a", [rids["bob_user"]])
        assert ei.value.status_code == 400

    def test_missing_runtime_id_rejected(self):
        from fastapi import HTTPException
        _seed_engines()
        user = {"id": 0, "username": "alice"}
        with pytest.raises(HTTPException) as ei:
            _validate_engine_runtime_ids(user, "gitcode:alice/repo-a", [99999999])
        assert ei.value.status_code == 400

    def test_revoked_credential_rejected(self):
        from fastapi import HTTPException
        rids = _seed_engines()
        user = {"id": 0, "username": "alice"}
        with pytest.raises(HTTPException) as ei:
            _validate_engine_runtime_ids(user, "gitcode:alice/repo-a", [rids["revoked"]])
        assert ei.value.status_code == 400

    def test_empty_list_broadcast_not_validated(self):
        _seed_engines()
        user = {"id": 0, "username": "alice"}
        _validate_engine_runtime_ids(user, "gitcode:alice/repo-a", [])

    def test_no_repo_key_keeps_user_scope_visibility(self):
        rids = _seed_engines()
        user = {"id": 0, "username": "alice"}
        _validate_engine_runtime_ids(user, "", [rids["global"], rids["own"]])


class TestAutopilotTaskApiEngineFilter:

    def _body(self, rids, name="i486_task_1"):
        return {
            "name": name,
            "repo_key": "gitcode:alice/repo-a",
            "instruction": "run daily check",
            "cron": "0 9 * * *",
            "max_retry": 3,
            "engine_runtime_ids": rids,
        }

    def test_create_with_authorized_engines_succeeds(self, api_client):
        rids = _seed_engines()
        r = api_client.post("/api/autopilot/tasks", json=self._body(
            [rids["global"], rids["own"], rids["repo_a"]]))
        assert r.status_code == 200, r.text

    def test_create_with_cross_repo_engine_rejected(self, api_client):
        rids = _seed_engines()
        r = api_client.post("/api/autopilot/tasks", json=self._body([rids["repo_b"]]))
        assert r.status_code == 400, r.text
        assert str(rids["repo_b"]) in r.json()["detail"]["message"]

    def test_create_with_other_user_engine_rejected(self, api_client):
        rids = _seed_engines()
        r = api_client.post("/api/autopilot/tasks", json=self._body([rids["bob_user"]]))
        assert r.status_code == 400, r.text

    def test_create_broadcast_empty_list_unaffected(self, api_client):
        _seed_engines()
        r = api_client.post("/api/autopilot/tasks", json=self._body([]))
        assert r.status_code == 200, r.text

    def test_update_with_cross_repo_engine_rejected(self, api_client):
        rids = _seed_engines()
        r = api_client.post("/api/autopilot/tasks", json=self._body(
            [rids["repo_a"]], name="i486_task_upd"))
        assert r.status_code == 200, r.text
        task_id = r.json()["id"]
        r2 = api_client.put(f"/api/autopilot/tasks/{task_id}", json={
            "engine_runtime_ids": [rids["repo_b"]]})
        assert r2.status_code == 400, r2.text

    def test_update_with_authorized_engine_succeeds(self, api_client):
        rids = _seed_engines()
        r = api_client.post("/api/autopilot/tasks", json=self._body(
            [rids["repo_a"]], name="i486_task_upd2"))
        assert r.status_code == 200, r.text
        task_id = r.json()["id"]
        r2 = api_client.put(f"/api/autopilot/tasks/{task_id}", json={
            "engine_runtime_ids": [rids["global"], rids["own"]]})
        assert r2.status_code == 200, r2.text

    def test_update_without_engine_field_unaffected(self, api_client):
        rids = _seed_engines()
        r = api_client.post("/api/autopilot/tasks", json=self._body(
            [rids["repo_a"]], name="i486_task_upd3"))
        assert r.status_code == 200, r.text
        task_id = r.json()["id"]
        r2 = api_client.put(f"/api/autopilot/tasks/{task_id}", json={
            "name": "i486_task_upd3_renamed"})
        assert r2.status_code == 200, r2.text
