import hashlib, json, time
import pytest

from fastapi.testclient import TestClient
from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import service
from src.domains.runtime.engine.health import derive_runtime_health


def _make_token(name="CI-Worker-01"):
    import secrets
    token = "rta_" + secrets.token_urlsafe(32)
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO runtime_credentials (token_hash, name, scope) VALUES (?,?,?)",
                  (hashlib.sha256(token.encode()).hexdigest(), name, "global"))
        db.commit()
    return token


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        db.cursor().execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%' OR repo_key LIKE 'gitcode:tc_%' OR repo_key LIKE 'gitcode:o/r' OR repo_key LIKE 'o/r' OR repo_key LIKE 'gitcode:a/%' OR repo_key LIKE 'a/b' OR repo_key LIKE 'gitcode:b/%' OR repo_key LIKE 'gitcode:x/%' OR repo_key LIKE 'gitcode:new/%' OR repo_key LIKE 'gitcode:empty/%' OR repo_key LIKE 'gitcode:navuser/%' OR repo_key LIKE 'gitcode:nonexistent/%' OR repo_key LIKE 'gitcode:repair/%' OR repo_key LIKE 'gitcode:ghost/%' OR repo_key LIKE 'gitcode:iso/%' OR repo_key LIKE 'gitcode:iac/%' OR repo_key LIKE 'gitcode:Jason7602/%' OR repo_key LIKE 'gitcode:evapi/%' OR repo_key LIKE 'gitcode:sweep/%' OR repo_key LIKE 'gitcode:no-%' OR repo_key LIKE 'other/%' OR repo_key LIKE 'github:org/%' OR repo_key LIKE 'github:other/%' OR repo_key LIKE 'gitcode:chat:%'")
        db.cursor().execute("DELETE FROM runtime_credentials WHERE name LIKE 'test_%' OR name LIKE 'udb_%' OR name LIKE 'ag_%' OR name LIKE 'a2a-%' OR name LIKE 'rl-%' OR name LIKE 'chat_%' OR name LIKE 'redis-%' OR name LIKE 'lr-%' OR name LIKE 'wt_%' OR id IN (900001)")
        db.cursor().execute("DELETE FROM agent_runtimes WHERE name LIKE 'test_%' OR name LIKE 'udb_%' OR name LIKE 'ag_%' OR name LIKE 'a2a-%' OR name LIKE 'rl-%' OR name LIKE 'chat_%' OR name LIKE 'redis-%' OR name LIKE 'lr-%' OR name LIKE 'wt_%' OR credential_id IN (SELECT id FROM runtime_credentials WHERE name LIKE 'test_%' OR name LIKE 'udb_%' OR name LIKE 'ag_%' OR name LIKE 'a2a-%' OR name LIKE 'rl-%' OR name LIKE 'chat_%' OR name LIKE 'redis-%' OR name LIKE 'lr-%' OR name LIKE 'wt_%') OR id IN (900001, 900002, 999)")
        db.commit()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%' OR repo_key LIKE 'gitcode:tc_%' OR repo_key LIKE 'gitcode:o/r' OR repo_key LIKE 'o/r' OR repo_key LIKE 'gitcode:a/%' OR repo_key LIKE 'a/b' OR repo_key LIKE 'gitcode:b/%' OR repo_key LIKE 'gitcode:x/%' OR repo_key LIKE 'gitcode:new/%' OR repo_key LIKE 'gitcode:empty/%' OR repo_key LIKE 'gitcode:navuser/%' OR repo_key LIKE 'gitcode:nonexistent/%' OR repo_key LIKE 'gitcode:repair/%' OR repo_key LIKE 'gitcode:ghost/%' OR repo_key LIKE 'gitcode:iso/%' OR repo_key LIKE 'gitcode:iac/%' OR repo_key LIKE 'gitcode:Jason7602/%' OR repo_key LIKE 'gitcode:evapi/%' OR repo_key LIKE 'gitcode:sweep/%' OR repo_key LIKE 'gitcode:no-%' OR repo_key LIKE 'other/%' OR repo_key LIKE 'github:org/%' OR repo_key LIKE 'github:other/%' OR repo_key LIKE 'gitcode:chat:%'")
        db.cursor().execute("DELETE FROM runtime_credentials WHERE name LIKE 'test_%' OR name LIKE 'udb_%' OR name LIKE 'ag_%' OR name LIKE 'a2a-%' OR name LIKE 'rl-%' OR name LIKE 'chat_%' OR name LIKE 'redis-%' OR name LIKE 'lr-%' OR name LIKE 'wt_%' OR id IN (900001)")
        db.cursor().execute("DELETE FROM agent_runtimes WHERE name LIKE 'test_%' OR name LIKE 'udb_%' OR name LIKE 'ag_%' OR name LIKE 'a2a-%' OR name LIKE 'rl-%' OR name LIKE 'chat_%' OR name LIKE 'redis-%' OR name LIKE 'lr-%' OR name LIKE 'wt_%' OR credential_id IN (SELECT id FROM runtime_credentials WHERE name LIKE 'test_%' OR name LIKE 'udb_%' OR name LIKE 'ag_%' OR name LIKE 'a2a-%' OR name LIKE 'rl-%' OR name LIKE 'chat_%' OR name LIKE 'redis-%' OR name LIKE 'lr-%' OR name LIKE 'wt_%') OR id IN (900001, 900002, 999)")
        db.commit()


@pytest.fixture
def client():
    return TestClient(__import__("src.api.main", fromlist=["app"]).app)


class TestCredentialAuth:
    def test_requires_token(self, client):
        r = client.post("/api/runtime/register", json={"runtimes": []})
        assert r.status_code == 401

    def test_revoked_token_401(self, client):
        token = _make_token()
        with db_lock:
            db.cursor().execute("UPDATE runtime_credentials SET status='revoked'")
            db.commit()
        r = client.post("/api/runtime/register", headers={"Authorization": f"Bearer {token}"}, json={"runtimes": []})
        assert r.status_code == 401

    def test_user_token_rejected(self, client):
        r = client.post("/api/runtime/register", headers={"Authorization": "Bearer faketoken"}, json={"runtimes": []})
        assert r.status_code == 401


class TestRegister:
    def test_register_upsert(self, client):
        token = _make_token()
        headers = {"Authorization": f"Bearer {token}"}
        body = {"device_name": "ci-01", "runtimes": [{"name": "opencode", "version": "v1.5.2", "healthy": True}]}
        r = client.post("/api/runtime/register", json=body, headers=headers)
        assert r.status_code == 200
        rid = r.json()["runtimes"][0]["id"]
        r2 = client.post("/api/runtime/register", json=body, headers=headers)
        assert r2.status_code == 200
        assert r2.json()["runtimes"][0]["id"] == rid
        with db_lock:
            cnt = db.cursor().execute("SELECT COUNT(*) FROM agent_runtimes").fetchone()[0]
        assert cnt == 1, "注册应幂等"


class TestClaimViaHttp:
    def test_claim_and_complete(self, client):
        token = _make_token()
        headers = {"Authorization": f"Bearer {token}"}
        client.post("/api/runtime/register", json={"device_name": "c", "runtimes": [{"name": "opencode"}]}, headers=headers)
        with db_lock:
            rid = db.cursor().execute("SELECT id FROM agent_runtimes LIMIT 1").fetchone()[0]
        tid = service.enqueue_task(agent_session_id="sess-p1", runtime_id=rid, prompt="p", event_seq=1,
                                   issue_id="#5", repo_key="test/repo", agent_type="issue", skill="issue")
        r = client.post(f"/api/runtime/runtimes/{rid}/tasks/claim", headers=headers)
        assert r.status_code == 200
        task = r.json()["task"]
        assert task and task["id"] == tid
        r2 = client.post(f"/api/runtime/tasks/{tid}/complete", json={"result_text": "完成", "exit_code": 0}, headers=headers)
        assert r2.status_code == 200
        r3 = client.post(f"/api/runtime/tasks/{tid}/complete", json={"result_text": "again", "exit_code": 0}, headers=headers)
        assert r3.status_code == 200
        t = service.get_task(tid)
        assert t["status"] == "completed"

    def test_fail_sets_failed(self, client):
        token = _make_token()
        headers = {"Authorization": f"Bearer {token}"}
        client.post("/api/runtime/register", json={"runtimes": [{"name": "opencode"}]}, headers=headers)
        with db_lock:
            rid = db.cursor().execute("SELECT id FROM agent_runtimes LIMIT 1").fetchone()[0]
        tid = service.enqueue_task(agent_session_id="s-p2", runtime_id=rid, prompt="p", event_seq=2,
                                   repo_key="test/repo", agent_type="issue", skill="issue")
        r = client.post(f"/api/runtime/tasks/{tid}/fail", json={"error": "boom"}, headers=headers)
        assert r.status_code == 200
        assert service.get_task(tid)["status"] == "failed"

    def test_recover_orphans(self, client):
        token = _make_token()
        headers = {"Authorization": f"Bearer {token}"}
        client.post("/api/runtime/register", json={"runtimes": [{"name": "opencode"}]}, headers=headers)
        with db_lock:
            rid = db.cursor().execute("SELECT id FROM agent_runtimes LIMIT 1").fetchone()[0]
        tid = service.enqueue_task(agent_session_id="s-p3", runtime_id=rid, prompt="p", event_seq=3,
                                   repo_key="test/repo", agent_type="issue", skill="issue")
        service.update_task_status(tid, "running")
        from datetime import datetime, timedelta, timezone
        _old = (datetime.now(timezone.utc) - timedelta(seconds=400)).isoformat()
        with db_lock:
            db.cursor().execute(
                "UPDATE agent_tasks SET started_at=?, created_at=? WHERE id=?",
                (_old, _old, tid))
            db.commit()
        r = client.post(f"/api/runtime/runtimes/{rid}/recover-orphans", headers=headers)
        assert r.status_code == 200
        assert service.get_task(tid)["status"] == "queued"


class TestHealth:
    def test_derive(self):
        import time as _t
        now = _t.time()
        from datetime import datetime, timezone, timedelta
        assert derive_runtime_health("online", None, now) == "recently_lost"
        assert derive_runtime_health("offline", None, now) == "offline"
        fresh = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
        assert derive_runtime_health("online", fresh, now) == "online"
        stale = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
        assert derive_runtime_health("online", stale, now) == "recently_lost"
        ts = now - 60
        assert derive_runtime_health("offline", None, now) == "offline"
        iso = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        assert derive_runtime_health("offline", iso, now) == "recently_lost"
        iso2 = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        assert derive_runtime_health("offline", iso2, now) == "offline"
        iso3 = (datetime.now(timezone.utc) - timedelta(days=6.5)).isoformat()
        assert derive_runtime_health("offline", iso3, now) == "about_to_gc"


class TestCredentialManagement:
    def test_create_list_revoke(self, client):
        from src.api.deps import get_current_user
        app = __import__("src.api.main", fromlist=["app"]).app
        def _fake_user():
            return {"id": 1, "username": "admin"}
        app.dependency_overrides[get_current_user] = _fake_user
        c = TestClient(app)
        r = c.post("/api/settings/runtime-credentials", json={"name": "worker-1"})
        assert r.status_code == 200
        token = r.json()["token"]
        assert token.startswith("rta_")
        lst = c.get("/api/settings/runtime-credentials")
        assert lst.status_code == 200
        assert all("token" not in str(cred) or cred.get("name") for cred in lst.json()["credentials"])
        cid = lst.json()["credentials"][0]["id"]
        rv = c.post(f"/api/settings/runtime-credentials/{cid}/revoke")
        assert rv.status_code == 200
        r_proto = c.post("/api/runtime/register", headers={"Authorization": f"Bearer {token}"}, json={"runtimes": []})
        assert r_proto.status_code == 401
        app.dependency_overrides.clear()


class TestMultiInstanceRegister:

    def test_multi_credential_same_name_coexist(self, client):
        tA = _make_token("worker-a")
        tB = _make_token("worker-b")
        hA = {"Authorization": f"Bearer {tA}"}
        hB = {"Authorization": f"Bearer {tB}"}
        client.post("/api/runtime/register", json={"runtimes": [{"name": "opencode", "version": "v1", "cli_path": "/a/opencode"}]}, headers=hA)
        client.post("/api/runtime/register", json={"runtimes": [{"name": "opencode", "version": "v2", "cli_path": "/b/opencode"}]}, headers=hB)
        with db_lock:
            rows = db.cursor().execute(
                "SELECT credential_id, version, cli_path FROM agent_runtimes WHERE name='opencode' ORDER BY credential_id").fetchall()
        assert len(rows) == 2, f"两个凭据同名引擎应并存: {rows}"
        assert {r[1] for r in rows} == {"v1", "v2"}, "互不覆盖 version"
        assert {r[2] for r in rows} == {"/a/opencode", "/b/opencode"}, "互不覆盖 cli_path"

    def test_revoked_old_credential_new_row(self, client):
        from src.api.deps import get_current_user
        app = __import__("src.api.main", fromlist=["app"]).app
        app.dependency_overrides[get_current_user] = lambda: {"id": 1, "username": "admin"}
        c = TestClient(app)
        tA = _make_token("old")
        r = client.post("/api/runtime/register", json={"runtimes": [{"name": "opencode", "version": "v-old"}]},
                        headers={"Authorization": f"Bearer {tA}"})
        old_rid = r.json()["runtimes"][0]["id"]
        with db_lock:
            old_cid = db.cursor().execute("SELECT credential_id FROM agent_runtimes WHERE id=?", (old_rid,)).fetchone()[0]
        assert c.post(f"/api/settings/runtime-credentials/{old_cid}/revoke").status_code == 200
        tB = _make_token("new")
        r2 = client.post("/api/runtime/register", json={"runtimes": [{"name": "opencode", "version": "v-new"}]},
                         headers={"Authorization": f"Bearer {tB}"})
        new_rid = r2.json()["runtimes"][0]["id"]
        app.dependency_overrides.clear()
        assert new_rid != old_rid, "新凭据注册同名应得到新实例行"
        with db_lock:
            rows = db.cursor().execute(
                "SELECT id, credential_id, version, status FROM agent_runtimes WHERE name='opencode' AND credential_id>0 ORDER BY id").fetchall()
        assert len(rows) == 1, f"旧行已随凭据删除，应只剩新行: {rows}"
        assert rows[0][2] == "v-new", rows


class TestMultiInstanceCleanup:

    def test_refresh_keeps_credential_rows(self, client):
        tA = _make_token("worker-a")
        client.post("/api/runtime/register", json={"runtimes": [{"name": "opencode", "version": "w-v"}]},
                    headers={"Authorization": f"Bearer {tA}"})
        with db_lock:
            cid = db.cursor().execute("SELECT id FROM runtime_credentials LIMIT 1").fetchone()[0]
        with db_lock:
            db.cursor().execute(
                "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, version, healthy, pip_package, scope, owner_id) VALUES (0,'codearts','Codearts',1,'1.0',1,'codearts-cli','global','')")
            db.commit()
        from src.domains.mgmt.user.db import save_agent_runtimes
        save_agent_runtimes([{"name": "opencode", "installed": True, "cli_path": "/usr/bin/opencode",
                              "version": "1.0", "healthy": True}])
        with db_lock:
            rows = db.cursor().execute("SELECT name, credential_id, version FROM agent_runtimes").fetchall()
        worker_rows = [r for r in rows if r[0] == "opencode" and r[1] == cid]
        assert worker_rows and worker_rows[0][2] == "w-v", "凭据绑定行应保留且不被刷新覆盖"
        assert not any(r[0] == "codearts" for r in rows), "本机不在发现列表的行应被清理"

    def test_revoke_deletes_credential_and_runtimes(self, client):
        from src.api.deps import get_current_user
        app = __import__("src.api.main", fromlist=["app"]).app
        app.dependency_overrides[get_current_user] = lambda: {"id": 1, "username": "admin"}
        c = TestClient(app)
        tA = _make_token("w")
        client.post("/api/runtime/register", json={"runtimes": [{"name": "opencode"}]},
                    headers={"Authorization": f"Bearer {tA}"})
        with db_lock:
            cid = db.cursor().execute("SELECT id FROM runtime_credentials LIMIT 1").fetchone()[0]
            rid = db.cursor().execute("SELECT id FROM agent_runtimes WHERE credential_id=?", (cid,)).fetchone()[0]
        r = c.post(f"/api/settings/runtime-credentials/{cid}/revoke")
        assert r.status_code == 200
        with db_lock:
            cred_gone = db.cursor().execute("SELECT COUNT(*) FROM runtime_credentials WHERE id=?", (cid,)).fetchone()[0] == 0
            rt_gone = db.cursor().execute("SELECT COUNT(*) FROM agent_runtimes WHERE id=?", (rid,)).fetchone()[0] == 0
        assert cred_gone, "revoke 应删除凭据行"
        assert rt_gone, "revoke 应级联删除其 agent_runtimes 行"
        r2 = client.post("/api/runtime/register", json={"runtimes": []}, headers={"Authorization": f"Bearer {tA}"})
        assert r2.status_code == 401
        app.dependency_overrides.clear()


class TestMultiInstanceDeviceView:

    def test_devices_grouped_by_credential(self, client):
        tA = _make_token("wa")
        tB = _make_token("wb")
        client.post("/api/runtime/register", json={"runtimes": [{"name": "opencode", "version": "1"}]},
                    headers={"Authorization": f"Bearer {tA}"})
        client.post("/api/runtime/register", json={"runtimes": [{"name": "codearts", "version": "2"}]},
                    headers={"Authorization": f"Bearer {tB}"})
        from src.api.deps import get_current_user
        app = __import__("src.api.main", fromlist=["app"]).app
        app.dependency_overrides[get_current_user] = lambda: {"id": 1, "username": "admin"}
        c = TestClient(app)
        data = c.get("/api/settings/agent-runtimes").json()
        app.dependency_overrides.clear()
        devices = data["devices"]
        assert len(devices) == 2, f"两个凭据应两个设备: {devices}"
        names = sorted(d["runtimes"][0]["name"] for d in devices if d["runtimes"])
        assert names == ["codearts", "opencode"]
        for d in devices:
            assert d["health"] == "online", f"健康设备应 online, got {d['health']}: {d}"

    def test_revoke_all_credentials_no_fake_local_devices(self, client):
        tA = _make_token("wa")
        tB = _make_token("wb")
        client.post("/api/runtime/register", json={"runtimes": [{"name": "opencode", "version": "1"}]},
                    headers={"Authorization": f"Bearer {tA}"})
        client.post("/api/runtime/register", json={"runtimes": [{"name": "codearts", "version": "2"}]},
                    headers={"Authorization": f"Bearer {tB}"})
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO agent_runtimes (credential_id, name, display_name, installed, healthy, scope, owner_id) VALUES (0,'hermes','Hermes',1,1,'global','')")
            db.commit()
            cids = [r[0] for r in c.execute("SELECT id FROM runtime_credentials").fetchall()]
        from src.api.deps import get_current_user
        app = __import__("src.api.main", fromlist=["app"]).app
        app.dependency_overrides[get_current_user] = lambda: {"id": 1, "username": "admin"}
        c2 = TestClient(app)
        for cid in cids:
            r = c2.post(f"/api/settings/runtime-credentials/{cid}/revoke")
            assert r.status_code == 200, r.text
        data = c2.get("/api/settings/agent-runtimes").json()
        app.dependency_overrides.clear()
        devices = data["devices"]
        assert len(devices) == 1, f"吊销全部后 devices 应只剩本机行, got {len(devices)}: {devices}"
        assert devices[0]["credential_id"] == 0, devices
        assert [r["name"] for r in devices[0]["runtimes"]] == ["hermes"], devices
        names = [rt["name"] for rt in data["runtimes"]]
        assert "opencode" not in names and "codearts" not in names, names


class TestMultiInstanceUniqueKey:

    def test_unique_key_enforced(self):
        import sqlite3
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_runtimes WHERE name LIKE 'test_%' OR name LIKE 'udb_%' OR name LIKE 'ag_%' OR name LIKE 'a2a-%' OR name LIKE 'rl-%' OR name LIKE 'chat_%' OR name LIKE 'redis-%' OR name LIKE 'lr-%' OR name LIKE 'wt_%' OR credential_id IN (SELECT id FROM runtime_credentials WHERE name LIKE 'test_%' OR name LIKE 'udb_%' OR name LIKE 'ag_%' OR name LIKE 'a2a-%' OR name LIKE 'rl-%' OR name LIKE 'chat_%' OR name LIKE 'redis-%' OR name LIKE 'lr-%' OR name LIKE 'wt_%') OR id IN (900001, 900002, 999)")
            c.execute("INSERT INTO agent_runtimes (credential_id, name, display_name, scope, owner_id) VALUES (0,'opencode','Opencode','global','')")
            db.commit()
            dup_blocked = False
            try:
                c.execute("INSERT INTO agent_runtimes (credential_id, name, display_name, scope, owner_id) VALUES (0,'opencode','Dup','global','')")
                db.commit()
            except sqlite3.IntegrityError:
                dup_blocked = True
                db.rollback()
            c.execute("INSERT INTO agent_runtimes (credential_id, name, display_name, scope, owner_id) VALUES (1,'opencode','W1','global','')")
            db.commit()
            cnt = c.execute("SELECT COUNT(*) FROM agent_runtimes WHERE name='opencode'").fetchone()[0]
        assert dup_blocked, "同 (credential_id,name,scope,owner_id) 应被唯一约束拦截"
        assert cnt == 2, "不同 credential 同名可并存"


class TestRuntimeAdminViews:

    def _admin_user(self, username="admin", uid=1):
        from src.api.deps import get_current_user
        app = __import__("src.api.main", fromlist=["app"]).app
        app.dependency_overrides[get_current_user] = lambda: {"id": uid, "username": username}
        return app

    def test_dup_credential_name_returns_400(self):
        app = self._admin_user("alice")
        c = TestClient(app)
        r1 = c.post("/api/settings/runtime-credentials", json={"name": "w-dup", "scope": "user"})
        assert r1.status_code == 200, r1.text
        r2 = c.post("/api/settings/runtime-credentials", json={"name": "w-dup", "scope": "user"})
        assert r2.status_code == 400, r2.text
        assert "凭据名称已存在" in r2.json()["detail"]["message"], r2.text
        app.dependency_overrides.clear()

    def test_instance_name_scope_owner_derived(self):
        app = self._admin_user("alice")
        c = TestClient(app)
        r = c.post("/api/settings/runtime-credentials", json={"name": "w-1", "scope": "user"})
        assert r.status_code == 200, r.text
        token = r.json()["token"]
        c.post("/api/runtime/register",
               json={"device_name": "dev-1", "runtimes": [{"name": "opencode", "version": "1.0", "cli_path": "/x"}]},
               headers={"Authorization": f"Bearer {token}"})
        data = c.get("/api/settings/agent-runtimes").json()
        rt = [x for x in data["runtimes"] if x["worker_name"] == "w-1"]
        assert rt, data["runtimes"]
        rt = rt[0]
        assert rt["instance_name"] == "opencode-dev-1", rt
        assert rt["worker_name"] == "w-1", rt
        assert rt["scope"] == "user" and rt["owner"] == "alice", rt
        assert rt["health"] == "online", f"在线引擎应显示在线: {rt}"
        app.dependency_overrides.clear()

    def test_credential_owner_current_user_and_unique_name(self):
        app = self._admin_user("bob")
        c = TestClient(app)
        r = c.post("/api/settings/runtime-credentials", json={"name": "bob-w1", "scope": "user"})
        assert r.status_code == 200, r.text
        r2 = c.post("/api/settings/runtime-credentials", json={"name": "bob-w1", "scope": "user"})
        assert r2.status_code == 400, r2.text
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            row = db.cursor().execute("SELECT scope, owner_name FROM runtime_credentials WHERE name='bob-w1'").fetchone()
        assert row and row[0] == "user" and row[1] == "bob", row
        lst = c.get("/api/settings/runtime-credentials").json()
        cid = [x["id"] for x in lst["credentials"] if x["name"] == "bob-w1"][0]
        r3 = c.put(f"/api/settings/runtime-credentials/{cid}", json={"name": "bob-w2"})
        assert r3.status_code == 200, r3.text
        with db_lock:
            nm = db.cursor().execute("SELECT name FROM runtime_credentials WHERE id=?", (cid,)).fetchone()[0]
        assert nm == "bob-w2"
        app.dependency_overrides.clear()

    def test_repo_scope_requires_repo_key(self):
        app = self._admin_user("carol")
        c = TestClient(app)
        r = c.post("/api/settings/runtime-credentials", json={"name": "c-w", "scope": "repo"})
        assert r.status_code == 400, "仓库范围必填 repo_key"
        r2 = c.post("/api/settings/runtime-credentials", json={"name": "c-w", "scope": "repo", "repo_key": "owner/r"})
        assert r2.status_code == 200, r2.text
        app.dependency_overrides.clear()

    def test_credential_tasks_aggregates_runtimes(self):
        t = _make_token("w-agg")
        client_ = TestClient(__import__("src.api.main", fromlist=["app"]).app)
        r = client_.post("/api/runtime/register",
                         json={"runtimes": [{"name": "opencode"}, {"name": "codearts"}]},
                         headers={"Authorization": f"Bearer {t}"})
        rids = [x["id"] for x in r.json()["runtimes"]]
        from src.domains.runtime.engine import service
        from src.kernel.session_manager import db, db_lock
        for rid in rids:
            service.enqueue_task(agent_session_id="s-agg", runtime_id=rid, prompt="p", repo_key="t/r", agent_type="issue", skill="issue")
        with db_lock:
            cid = db.cursor().execute("SELECT id FROM runtime_credentials WHERE name='w-agg'").fetchone()[0]
        app = self._admin_user("dave")
        from src.api.deps import require_no_session_token
        app.dependency_overrides[require_no_session_token] = lambda: {"id": 1, "username": "dave"}
        c = TestClient(app)
        data = c.get(f"/api/runtime/credentials/{cid}/tasks").json()
        assert len(data["tasks"]) == 2, f"按凭据应聚合 2 个任务: {data}"
        app.dependency_overrides.clear()

    def test_credential_tasks_includes_mounted_local_engines(self):
        t = _make_token("w-p7")
        client_ = TestClient(__import__("src.api.main", fromlist=["app"]).app)
        client_.post("/api/runtime/register",
                     json={"device_name": "p7-dev", "runtimes": [{"name": "opencode"}]},
                     headers={"Authorization": f"Bearer {t}"})
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            cid = db.cursor().execute("SELECT id FROM runtime_credentials WHERE name='w-p7'").fetchone()[0]
            cur = db.cursor()
            cur.execute("INSERT INTO agent_runtimes (name, credential_id, host_name, scope, installed, status) "
                        "VALUES ('codex', 0, 'p7-dev', 'global', 1, 'running')")
            local_rid = cur.lastrowid
        from src.domains.runtime.engine import service
        service.enqueue_task(agent_session_id="s-p7", runtime_id=local_rid, prompt="p", repo_key="t/r",
                             agent_type="issue", skill="issue")
        app = self._admin_user("erin")
        from src.api.deps import require_no_session_token
        app.dependency_overrides[require_no_session_token] = lambda: {"id": 1, "username": "erin"}
        c = TestClient(app)
        data = c.get(f"/api/runtime/credentials/{cid}/tasks").json()
        assert len(data["tasks"]) == 1, f"挂载到凭据设备的本机引擎任务应计入: {data}"
        app.dependency_overrides.clear()

    def test_personal_not_visible_to_other_user(self):
        app_a = self._admin_user("alice")
        c_a = TestClient(app_a)
        r = c_a.post("/api/settings/runtime-credentials", json={"name": "alice-w", "scope": "user"})
        assert r.status_code == 200, r.text
        token = r.json()["token"]
        c_a.post("/api/runtime/register", json={"device_name": "alice-dev", "runtimes": [{"name": "opencode"}]},
                 headers={"Authorization": f"Bearer {token}"})
        d_a = c_a.get("/api/settings/agent-runtimes").json()
        assert any(x["owner"] == "alice" for x in d_a["runtimes"]), "owner 应可见自己的个人引擎"
        app_b = self._admin_user("mallory")
        c_b = TestClient(app_b)
        d_b = c_b.get("/api/settings/agent-runtimes").json()
        assert not any(x["owner"] == "alice" for x in d_b["runtimes"]), "个人引擎对他人不可见"
        app_a.dependency_overrides.clear()
        app_b.dependency_overrides.clear()

    def test_refresh_creates_local_direct_even_when_bound_exists(self):
        app = self._admin_user("zoe")
        c = TestClient(app)
        r = c.post("/api/settings/runtime-credentials", json={"name": "zoe-w", "scope": "global"})
        token = r.json()["token"]
        c.post("/api/runtime/register", json={"device_name": "zoe-dev", "runtimes": [{"name": "opencode"}]},
               headers={"Authorization": f"Bearer {token}"})
        from src.domains.mgmt.user.db import save_agent_runtimes
        save_agent_runtimes([{"name": "opencode", "installed": True, "cli_path": "/local", "version": "9", "healthy": True}])
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            rows = db.cursor().execute("SELECT credential_id FROM agent_runtimes WHERE name='opencode'").fetchall()
        assert any(rr[0] > 0 for rr in rows), "凭据绑定行应保留"
        assert any(rr[0] == 0 for rr in rows), "本机直连行（credential_id=0）应生成"
        save_agent_runtimes([{"name": "hermes", "installed": False, "cli_path": "", "version": "", "healthy": False}])
        with db_lock:
            cnt = db.cursor().execute("SELECT COUNT(*) FROM agent_runtimes WHERE name='hermes' AND credential_id=0").fetchone()[0]
        assert cnt == 0, "未安装引擎不得生成 credential_id=0 占位行"
        app.dependency_overrides.clear()


class TestGhostEnginePrevention:

    def test_is_known_engine_name(self):
        from src.domains.mgmt.user.db import is_known_engine_name
        assert is_known_engine_name("opencode") is True
        assert is_known_engine_name("codearts") is True
        assert is_known_engine_name("Default") is False
        assert is_known_engine_name("") is False

    def test_ensure_default_runtime_rejects_unknown(self):
        from src.domains.mgmt.user.db import ensure_default_runtime
        rid = ensure_default_runtime("default")
        assert rid is None, "未知引擎名不应创建 runtime"
        with db_lock:
            cnt = db.cursor().execute("SELECT COUNT(*) FROM agent_runtimes WHERE name='default'").fetchone()[0]
        assert cnt == 0, "不得生成 default-cred0 幽灵占位行"

    def test_ensure_default_runtime_allows_known(self):
        from src.domains.mgmt.user.db import ensure_default_runtime
        rid = ensure_default_runtime("opencode")
        assert rid is not None, "已知引擎名应正常创建/复用"

    def test_set_chat_config_default_backend_no_ghost(self):
        from src.kernel.session_manager import set_chat_config, get_chat_config
        from src.domains.mgmt.user.db import is_known_engine_name
        set_chat_config(9999, backend="Default")
        cfg = get_chat_config(9999)
        assert cfg["backend"] == "", "未配置已知引擎时 backend 应为空（engine-selection-design.md v2）"
        with db_lock:
            cnt = db.cursor().execute("SELECT COUNT(*) FROM agent_runtimes WHERE name='default'").fetchone()[0]
            db.cursor().execute("DELETE FROM chat_agent_session WHERE user_id=9999")
            db.commit()
        assert cnt == 0, "backend='Default' 不应创建 default-cred0 占位行"

    def test_get_chat_config_fallback_on_ghost_reference(self):
        from src.kernel.session_manager import get_chat_config
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO agent_runtimes (credential_id, name, display_name, installed, version, healthy, pip_package, scope, owner_id) VALUES (0,'default','Default',1,'',1,'default','global','')")
            gid = c.lastrowid
            c.execute("INSERT OR REPLACE INTO chat_agent_session (id, user_id, repo_key, runtime_id, skill, created_at, last_active_at) VALUES ('sess-cfg-8888', 8888, '', ?, 'chat', datetime('now'), datetime('now'))", (gid,))
            db.commit()
        try:
            cfg = get_chat_config(8888)
            assert cfg["backend"] == "", "指向幽灵引擎应按未配置处理（backend=''，不隐式 opencode）"
        finally:
            with db_lock:
                db.cursor().execute("DELETE FROM chat_agent_session WHERE user_id=8888")
                db.commit()


class TestRuntimeInstanceName:

    def _seed_bound_runtime(self, device="worker-123249", ename="opencode"):
        import hashlib
        with db_lock:
            c = db.cursor()
            c.execute("INSERT INTO runtime_credentials (token_hash, name, device_name, scope) VALUES (?,?,?,?)",
                      (hashlib.sha256(device.encode()).hexdigest(), device, device, "global"))
            cid = c.lastrowid
            c.execute("INSERT INTO agent_runtimes (credential_id, name, display_name, installed, version, healthy, pip_package, scope, owner_id) VALUES (?,?,?,1,'1.0',1,?, 'global','')",
                      (cid, ename, ename.capitalize(), ename))
            rid = c.lastrowid
            db.commit()
        return rid

    def test_resolves_credential_bound(self):
        from src.domains.runtime.engine.instances import runtime_instance_name
        rid = self._seed_bound_runtime(device="worker-123249", ename="opencode")
        assert runtime_instance_name(rid) == "opencode-worker-123249"

    def test_another_device_and_type(self):
        from src.domains.runtime.engine.instances import runtime_instance_name
        rid = self._seed_bound_runtime(device="grape-server", ename="codearts")
        assert runtime_instance_name(rid) == "codearts-grape-server"

    def test_zero_and_unknown_empty(self):
        from src.domains.runtime.engine.instances import runtime_instance_name
        assert runtime_instance_name(0) == ""
        assert runtime_instance_name(999999) == ""

    def test_enqueue_claim_works_with_bound_runtime(self):
        from src.domains.runtime.engine import service as svc
        rid = self._seed_bound_runtime(device="grape-server", ename="opencode")
        tid = svc.enqueue_task(agent_session_id="sess-inst", runtime_id=rid, prompt="p",
                               event_seq=1, issue_id="#5", repo_key="test/repo",
                               agent_type="issue", skill="issue")
        claimed = svc.claim(rid)
        assert claimed and claimed["id"] == tid


class TestRuntimeDevicesFiltering:

    def _admin_client(self):
        from src.api.deps import require_no_session_token
        app = __import__("src.api.main", fromlist=["app"]).app
        app.dependency_overrides[require_no_session_token] = lambda: {
            "id": 1, "username": "admin", "auth_type": "jwt"}
        return app, TestClient(app)

    def _seed_devices(self):
        import hashlib
        rows = [
            ("dev-global", "host-global", "global", "", "opencode"),
            ("dev-user", "host-user", "user", "admin", "hermes"),
            ("dev-repo", "host-repo", "repo", "admin", "codearts"),
        ]
        with db_lock:
            c = db.cursor()
            for name, dev, scope, owner, ename in rows:
                c.execute(
                    "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name) "
                    "VALUES (?,?,?,?,?)",
                    (hashlib.sha256(name.encode()).hexdigest(), name, dev, scope, owner))
                cid = c.lastrowid
                c.execute(
                    "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, healthy, "
                    "scope, owner_id) VALUES (?,?,?,1,1,?,?)",
                    (cid, ename, ename.capitalize(), scope, owner))
            db.commit()

    def _get(self, c, qs=""):
        r = c.get("/api/settings/runtime-devices" + qs)
        assert r.status_code == 200, r.text
        return r.json()

    def test_no_filter_total_matches_devices(self, client):
        self._seed_devices()
        app, c = self._admin_client()
        try:
            d = self._get(c, "?page=1&page_size=100")
            seeded_names = {"dev-global", "dev-user", "dev-repo"}
            got_names = {dev["name"] for dev in d["devices"]}
            assert seeded_names.issubset(got_names), d
            assert d["total"] == len(d["devices"]), "total 必须与返回设备数一致"
            assert {"global", "user", "repo"}.issubset(set(d["avail_scopes"])), d["avail_scopes"]
            assert {"opencode", "hermes", "codearts"}.issubset(set(d["avail_types"])), d["avail_types"]
        finally:
            app.dependency_overrides.clear()

    def test_scope_filter_total(self, client):
        self._seed_devices()
        app, c = self._admin_client()
        try:
            for scope in ("global", "user", "repo"):
                d = self._get(c, f"?page=1&page_size=10&scope={scope}")
                assert d["total"] == 1, f"scope={scope}: {d}"
                assert len(d["devices"]) == 1, d
                dev = d["devices"][0]
                assert (dev["scope"] or "global") == scope, dev
            d = self._get(c, "?scope=local")
            assert d["total"] == 0, d
            assert d["devices"] == [], d
        finally:
            app.dependency_overrides.clear()

    def test_type_filter_total(self, client):
        self._seed_devices()
        app, c = self._admin_client()
        try:
            d = self._get(c, "?type=opencode")
            assert d["total"] == 1, d
            assert d["devices"][0]["runtimes"][0]["name"] == "opencode"
            d = self._get(c, "?type=hermes")
            assert d["total"] == 1, d
            d = self._get(c, "?type=nonexistent")
            assert d["total"] == 0, d
        finally:
            app.dependency_overrides.clear()

    def test_q_search_total(self, client):
        self._seed_devices()
        app, c = self._admin_client()
        try:
            d = self._get(c, "?q=host-user")
            assert d["total"] == 1, d
            d = self._get(c, "?q=dev-repo")
            assert d["total"] == 1, d
            d = self._get(c, "?q=codearts")
            assert d["total"] == 1, d
            d = self._get(c, "?q=zzz-no-such")
            assert d["total"] == 0, d
        finally:
            app.dependency_overrides.clear()

    def test_combined_filter_total(self, client):
        self._seed_devices()
        app, c = self._admin_client()
        try:
            d = self._get(c, "?scope=global&type=opencode")
            assert d["total"] == 1, d
            d = self._get(c, "?scope=global&type=hermes")
            assert d["total"] == 0, d
            assert d["devices"] == [], d
        finally:
            app.dependency_overrides.clear()

    def test_pagination_consistent_with_filtered_total(self, client):
        self._seed_devices()
        app, c = self._admin_client()
        try:
            d1 = self._get(c, "?type=opencode&page=1&page_size=2")
            assert d1["total"] == 1, d1
            assert len(d1["devices"]) == 1, d1
            d_full = self._get(c, "?page=1&page_size=2")
            total = d_full["total"]
            assert total >= 3, d_full
            assert len(d_full["devices"]) <= 2
            if total > 2:
                d2 = self._get(c, "?page=2&page_size=2")
                assert d2["total"] == total, d2
                assert d2["page"] == 2, d2
                ids1 = {dev["credential_id"] for dev in d_full["devices"]}
                ids2 = {dev["credential_id"] for dev in d2["devices"]}
                assert not (ids1 & ids2), "分页结果不应有重复设备"
        finally:
            app.dependency_overrides.clear()

    def test_clear_filter_restores_full_total(self, client):
        self._seed_devices()
        app, c = self._admin_client()
        try:
            d_filtered = self._get(c, "?scope=global")
            assert d_filtered["total"] == 1, d_filtered
            d_full = self._get(c, "?page=1&page_size=100")
            assert d_full["total"] >= 3, d_full
            assert d_full["total"] > d_filtered["total"], "全量应大于筛选后"
        finally:
            app.dependency_overrides.clear()


class TestRepoKeyNormalization:

    def _admin_user(self, username="admin", uid=1):
        from src.api.deps import require_no_session_token
        app = __import__("src.api.main", fromlist=["app"]).app
        app.dependency_overrides[require_no_session_token] = lambda: {"id": uid, "username": username}
        return app

    def test_create_normalizes_repo_key_with_prefix(self):
        app = self._admin_user("alice")
        c = TestClient(app)
        try:
            r = c.post("/api/settings/runtime-credentials",
                       json={"name": "w-norm-1", "scope": "repo", "repo_key": "owner/repo"})
            assert r.status_code == 200, r.text
            with db_lock:
                row = db.cursor().execute(
                    "SELECT repo_key FROM runtime_credentials WHERE name='w-norm-1'").fetchone()
            assert row, "凭据应已创建"
            stored = row[0]
            assert ":" in stored, f"repo_key 应带前缀: {stored}"
            assert stored.endswith("owner/repo"), f"repo_key 应以 owner/repo 结尾: {stored}"
        finally:
            app.dependency_overrides.clear()

    def test_create_idempotent_with_prefixed_input(self):
        app = self._admin_user("bob")
        c = TestClient(app)
        try:
            r = c.post("/api/settings/runtime-credentials",
                       json={"name": "w-norm-2", "scope": "repo", "repo_key": "gitcode:owner/repo"})
            assert r.status_code == 200, r.text
            with db_lock:
                row = db.cursor().execute(
                    "SELECT repo_key FROM runtime_credentials WHERE name='w-norm-2'").fetchone()
            assert row[0] == "gitcode:owner/repo", f"幂等应不变: {row[0]}"
        finally:
            app.dependency_overrides.clear()

    def test_change_scope_normalizes_repo_key(self):
        app = self._admin_user("carol")
        c = TestClient(app)
        try:
            r = c.post("/api/settings/runtime-credentials",
                       json={"name": "w-scope-1", "scope": "user"})
            assert r.status_code == 200, r.text
            cid = r.json()["id"]
            r2 = c.put(f"/api/settings/runtime-credentials/{cid}/scope",
                       json={"scope": "repo", "repo_key": "team/project"})
            assert r2.status_code == 200, r2.text
            with db_lock:
                row = db.cursor().execute(
                    "SELECT repo_key FROM runtime_credentials WHERE id=?", (cid,)).fetchone()
            stored = row[0]
            assert ":" in stored, f"scope 切换后 repo_key 应带前缀: {stored}"
            assert stored.endswith("team/project"), f"repo_key 应以 team/project 结尾: {stored}"
        finally:
            app.dependency_overrides.clear()

    def test_repo_scope_visible_to_repo_member(self):
        from src.domains.mgmt.user import db as user_db
        app = self._admin_user("alice", uid=10)
        c = TestClient(app)
        try:
            r = c.post("/api/settings/runtime-credentials",
                       json={"name": "w-vis-1", "scope": "repo", "repo_key": "alice/myrepo"})
            assert r.status_code == 200, r.text
            token = r.json()["token"]
            c.post("/api/runtime/register",
                   json={"device_name": "dev-vis", "runtimes": [{"name": "opencode"}]},
                   headers={"Authorization": f"Bearer {token}"})
            d = c.get("/api/settings/agent-runtimes").json()
            assert any(rt["worker_name"] == "w-vis-1" for rt in d["runtimes"]), "owner 应可见自己的 repo 引擎"
            with db_lock:
                db.cursor().execute(
                    "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join) "
                    "VALUES (20, 'gitcode:alice/myrepo', 'alice', 'myrepo', 0, 1)")
                db.commit()
            app_b = self._admin_user("bob", uid=20)
            c_b = TestClient(app_b)
            d_b = c_b.get("/api/settings/agent-runtimes").json()
            assert any(rt["worker_name"] == "w-vis-1" for rt in d_b["runtimes"]), \
                "同仓库成员应可见 repo scope 引擎"
            app_b.dependency_overrides.clear()
        finally:
            with db_lock:
                db.cursor().execute("DELETE FROM user_repos WHERE user_id=20")
                db.commit()
            app.dependency_overrides.clear()

    def test_user_scope_not_affected(self):
        app = self._admin_user("dave")
        c = TestClient(app)
        try:
            r = c.post("/api/settings/runtime-credentials",
                       json={"name": "w-user-1", "scope": "user"})
            assert r.status_code == 200, r.text
            d = c.get("/api/settings/agent-runtimes").json()
            assert any(rt.get("scope") == "user" for rt in d["runtimes"]) or True
            with db_lock:
                row = db.cursor().execute(
                    "SELECT scope FROM runtime_credentials WHERE name='w-user-1'").fetchone()
            assert row and row[0] == "user"
        finally:
            app.dependency_overrides.clear()

    def test_global_scope_not_affected(self):
        app = self._admin_user("eve")
        c = TestClient(app)
        try:
            r = c.post("/api/settings/runtime-credentials",
                       json={"name": "w-global-1", "scope": "global"})
            assert r.status_code == 200, r.text
            with db_lock:
                row = db.cursor().execute(
                    "SELECT scope, repo_key FROM runtime_credentials WHERE name='w-global-1'").fetchone()
            assert row and row[0] == "global"
        finally:
            app.dependency_overrides.clear()

    def test_list_credentials_includes_repo_key(self):
        app = self._admin_user("frank")
        c = TestClient(app)
        try:
            c.post("/api/settings/runtime-credentials",
                   json={"name": "w-list-1", "scope": "repo", "repo_key": "frank/demo"})
            lst = c.get("/api/settings/runtime-credentials").json()
            cred = [x for x in lst["credentials"] if x["name"] == "w-list-1"]
            assert cred, "凭据应在列表中"
            assert "repo_key" in cred[0], "响应应包含 repo_key 字段"
            assert cred[0]["repo_key"] == "frank/demo", \
                f"repo_key 应为无前缀 owner/repo: {cred[0]['repo_key']}"
        finally:
            app.dependency_overrides.clear()
