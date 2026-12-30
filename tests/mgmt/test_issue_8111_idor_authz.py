import hashlib
import secrets

import pytest
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.kernel.session_manager import db, db_lock

ALICE = {"id": "8111a", "username": "i8111_alice", "auth_type": "jwt",
         "is_platform_admin": False}
BOB = {"id": "8111b", "username": "i8111_bob", "auth_type": "jwt",
       "is_platform_admin": False}
ADMIN = {"id": "8111admin", "username": "i8111_admin", "auth_type": "jwt",
         "is_platform_admin": True}
ALICE_REPO = "gitcode:i8111alice/repo1"
_current = {"user": ALICE}


def _fake_user():
    return dict(_current["user"])


@pytest.fixture
def client():
    from src.api.main import app
    app.dependency_overrides[get_current_user_or_api_key] = _fake_user
    yield TestClient(app)
    app.dependency_overrides.pop(get_current_user_or_api_key, None)


def _cleanup():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id IN "
                  "(SELECT id FROM agent_runtimes WHERE name LIKE 'i8111_%' OR credential_id IN "
                  "(SELECT id FROM runtime_credentials WHERE name LIKE 'i8111_%'))")
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 'i8111_%' OR credential_id IN "
                  "(SELECT id FROM runtime_credentials WHERE name LIKE 'i8111_%')")
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE 'i8111_%'")
        c.execute("DELETE FROM agent_tasks WHERE id LIKE 'i8111_%'")
        c.execute("DELETE FROM devops_agent_session WHERE id LIKE 'i8111_%'")
        c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:i8111%'")
        c.execute("DELETE FROM grape_t_repo_host_failures WHERE repo_key LIKE 'gitcode:i8111%'")
        c.execute("DELETE FROM managed_repos WHERE repo_key LIKE 'gitcode:i8111%'")
        c.execute("DELETE FROM user_repos WHERE repo_key LIKE 'gitcode:i8111%'")
        c.execute("DELETE FROM admin_accounts WHERE username LIKE 'i8111_%'")
        db.commit()


@pytest.fixture(autouse=True)
def _isolate():
    _cleanup()
    _current["user"] = ALICE
    yield
    _current["user"] = ALICE
    _cleanup()


def _mk_credential(owner_id=ALICE["id"], owner_name=ALICE["username"],
                   max_concurrent=0, status="active"):
    token = "rta_" + secrets.token_urlsafe(24)
    name = "i8111_cred_" + secrets.token_hex(4)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, "
            "owner_id, owner_name, status, max_concurrent) VALUES (?,?,?,?,?,?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(), name, "i8111_device",
             "user", owner_id, owner_name, status, max_concurrent))
        cid = c.lastrowid
        db.commit()
    return cid, name, token


def _mk_runtime(owner_id=ALICE["id"], owner_name=ALICE["username"], scope="user"):
    cid, _, token = _mk_credential(owner_id, owner_name)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, status, "
            "healthy, installed, scope, owner_id, agent_tags, scene_tags) "
            "VALUES (?,?,?,'online',1,1,?,?,?,?)",
            ("i8111_rt_" + secrets.token_hex(3), "i8111", cid, scope, owner_id,
             '["chat"]', '["default"]'))
        rid = c.lastrowid
        c.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?,?,1)",
                  (rid, "chat"))
        db.commit()
    return cid, rid, token


def _seed_repo(repo_key=ALICE_REPO):
    owner, repo = repo_key.split(":", 1)[1].split("/", 1)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, "
            "full_name, deploy_url) VALUES (?,?,?,?,?)",
            (repo_key, owner, repo, f"{owner}/{repo}", "https://example.com/deploy"))
        c.execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join) "
            "VALUES (?,?,?,?,1,1)", (ALICE["id"], repo_key, owner, repo))
        db.commit()


def _mk_task(task_id, repo_key=ALICE_REPO, status="running", user_id=ALICE["id"]):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, issue_id, "
            "repo_key, agent_type, prompt, status, user_id, account) "
            "VALUES (?,?,0,0,'#8111',?,'coding','p',?,?,?)",
            (task_id, "i8111_sess_" + task_id, repo_key, status, user_id, ALICE["username"]))
        db.commit()


def _cred_row(cid):
    with db_lock:
        row = db.cursor().execute(
            "SELECT name, max_concurrent FROM runtime_credentials WHERE id=?", (cid,)).fetchone()
    return (row[0], int(row[1] or 0)) if row else None


class TestRuntimeCredentialRenameAuthz:
    def test_cross_owner_invalid_body_403_and_unchanged(self, client):
        cid, name, _ = _mk_credential(max_concurrent=2)
        _current["user"] = BOB
        r = client.put(
            f"/api/settings/runtime-credentials/{cid}",
            json={"name": "i8111_hacked", "max_concurrent": "not-an-int"})
        assert r.status_code == 403, r.text
        assert _cred_row(cid) == (name, 2)
        r2 = client.put(
            f"/api/settings/runtime-credentials/{cid}",
            json={"name": "i8111_hacked2", "max_concurrent": 9})
        assert r2.status_code == 403, r2.text
        assert _cred_row(cid) == (name, 2)

    def test_owner_can_rename(self, client):
        cid, _, _ = _mk_credential(max_concurrent=2)
        _current["user"] = ALICE
        r = client.put(
            f"/api/settings/runtime-credentials/{cid}",
            json={"name": "i8111_renamed", "max_concurrent": 3})
        assert r.status_code == 200, r.text
        assert _cred_row(cid) == ("i8111_renamed", 3)


class TestTaskWriteAuthz:
    def test_cross_owner_cancel_and_converge_403_before_body_validation(self, client):
        _seed_repo()
        tid = "i8111_task_cancel"
        _mk_task(tid)
        _current["user"] = BOB
        headers = {"Content-Type": "application/json"}
        r = client.post(f"/api/runtime/tasks/{tid}/cancel", content=b"{not json", headers=headers)
        assert r.status_code == 403, r.text
        r2 = client.post(f"/api/runtime/tasks/{tid}/converge-event",
                         content=b"{not json", headers=headers)
        assert r2.status_code == 403, r2.text
        with db_lock:
            status = db.cursor().execute(
                "SELECT status FROM agent_tasks WHERE id=?", (tid,)).fetchone()[0]
        assert status == "running"

    def test_repo_member_can_cancel(self, client):
        _seed_repo()
        tid = "i8111_task_cancel_ok"
        _mk_task(tid)
        _current["user"] = ALICE
        r = client.post(f"/api/runtime/tasks/{tid}/cancel")
        assert r.status_code == 200, r.text
        with db_lock:
            status = db.cursor().execute(
                "SELECT status FROM agent_tasks WHERE id=?", (tid,)).fetchone()[0]
        assert status == "cancelled"


class TestAdminEndpointsAuthz:
    def _override_admin_user(self, monkeypatch):
        from src.api.main import app
        from src.api.deps import get_current_user_or_api_key_or_admin
        monkeypatch.setitem(app.dependency_overrides,
                            get_current_user_or_api_key_or_admin, _fake_user)

    def test_ordinary_user_forbidden(self, client, monkeypatch):
        from src.domains.runtime.engine import service as _svc
        self._override_admin_user(monkeypatch)
        monkeypatch.setattr(_svc, "batch_recover_stale_tasks", lambda: {"recovered": 0})
        _current["user"] = BOB
        for method, path in (
            ("get", "/api/runtime/admin/event-bus"),
            ("get", "/api/runtime/admin/machine-health"),
            ("post", "/api/runtime/admin/batch-recover"),
        ):
            r = getattr(client, method)(path)
            assert r.status_code == 403, (path, r.text)

    def test_platform_admin_allowed(self, client, monkeypatch):
        from src.domains.runtime.engine import service as _svc
        self._override_admin_user(monkeypatch)
        monkeypatch.setattr(_svc, "batch_recover_stale_tasks", lambda: {"recovered": 0})
        _current["user"] = ADMIN
        for method, path in (
            ("get", "/api/runtime/admin/event-bus"),
            ("get", "/api/runtime/admin/machine-health"),
            ("post", "/api/runtime/admin/batch-recover"),
        ):
            r = getattr(client, method)(path)
            assert r.status_code == 200, (path, r.text)


    def test_platform_admin_jwt_allowed(self, client, monkeypatch):
        from src.kernel.auth_sdk.jwt_utils import create_access_token
        from src.domains.runtime.engine import service as _svc
        monkeypatch.setattr(_svc, "batch_recover_stale_tasks", lambda: {"recovered": 0})
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO admin_accounts (username, password_hash, is_super, token_version) "
                "VALUES ('i8111_admin_jwt', 'x', 1, 3)")
            admin_id = c.lastrowid
            db.commit()
        token = create_access_token(admin_id, "i8111_admin_jwt", token_version=3, role="admin")
        cli = TestClient(client.app)
        headers = {"Authorization": f"Bearer {token}"}
        for method, path in (
            ("get", "/api/runtime/admin/event-bus"),
            ("get", "/api/runtime/admin/machine-health"),
        ):
            r = getattr(cli, method)(path, headers=headers)
            assert r.status_code == 200, (path, r.text)


class TestRuntimeMetadataAuthz:
    def test_batch_repo_visibility_subset(self):
        from src.domains.mgmt.repo_visibility import readable_repo_key_subset
        _seed_repo()
        got = readable_repo_key_subset(
            ALICE["id"], {ALICE_REPO, "gitcode:i8111bob/repo2", ""})
        assert got == {ALICE_REPO}

    def test_private_worker_cross_user_forbidden(self, client):
        _, rid, _ = _mk_runtime()
        _current["user"] = BOB
        for method, path, payload in (
            ("get", f"/api/runtime/runtimes/{rid}/sessions", None),
            ("post", f"/api/runtime/runtimes/{rid}/refresh-skills", None),
            ("get", f"/api/runtime/runtimes/{rid}/role-tags", None),
            ("get", f"/api/runtime/runtimes/{rid}/scene-tags", None),
            ("get", f"/api/settings/agent-runtimes/{rid}/tags", None),
        ):
            r = getattr(client, method)(path, json=payload) if payload is not None else \
                getattr(client, method)(path)
            assert r.status_code == 403, (path, r.text)

    def test_owner_can_read_and_refresh(self, client):
        _seed_repo()
        cid, rid, token = _mk_runtime()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO devops_agent_session (id, repo_key, agent_type, runtime_id, status) "
                "VALUES (?,?,?,?,'idle')",
                ("i8111_sess_owner", ALICE_REPO, "coding", rid))
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
                "agent_type, prompt, status, user_id, account) "
                "VALUES (?,?,?,?, 'coding','p','completed',?,?)",
                ("i8111_task_owner", "i8111_sess_owner", rid, ALICE_REPO,
                 ALICE["id"], ALICE["username"]))
            c.execute(
                "INSERT INTO devops_agent_session (id, repo_key, agent_type, runtime_id, status) "
                "VALUES (?,?,?,?,'idle')",
                ("i8111_sess_other", "gitcode:i8111bob/repo2", "coding", rid))
            c.execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
                "agent_type, prompt, status, user_id, account) "
                "VALUES (?,?,?,?, 'coding','p','completed',?,?)",
                ("i8111_task_other", "i8111_sess_other", rid, "gitcode:i8111bob/repo2",
                 BOB["id"], BOB["username"]))
            db.commit()
        _current["user"] = ALICE
        for path in (
            f"/api/runtime/runtimes/{rid}/role-tags",
            f"/api/runtime/runtimes/{rid}/scene-tags",
            f"/api/settings/agent-runtimes/{rid}/tags",
        ):
            assert client.get(path).status_code == 200, path
        rs = client.get(f"/api/runtime/runtimes/{rid}/sessions")
        assert rs.status_code == 200, rs.text
        ids = {s["id"] for s in rs.json()["sessions"]}
        assert "i8111_sess_owner" in ids and "i8111_sess_other" not in ids
        rr = client.post(f"/api/runtime/runtimes/{rid}/refresh-skills")
        assert rr.status_code == 200, rr.text
        client_worker = TestClient(client.app)
        rw = client_worker.get(
            f"/api/runtime/runtimes/{rid}/tags",
            headers={"Authorization": f"Bearer {token}"})
        assert rw.status_code == 200, rw.text

    def test_other_worker_credential_tags_forbidden(self, client):
        _, rid, _ = _mk_runtime()
        _, _, bob_token = _mk_credential(BOB["id"], BOB["username"])
        r = client.get(
            f"/api/runtime/runtimes/{rid}/tags",
            headers={"Authorization": f"Bearer {bob_token}"})
        assert r.status_code == 403, r.text


class TestRepoDiagnosticsAuthz:
    def test_deploy_url_and_host_failure_cross_user_forbidden(self, client):
        from src.domains.mgmt.user.db import upsert_host_status
        _seed_repo()
        upsert_host_status(ALICE_REPO, "failed", "resolve_token", "TOKEN_MISSING")
        _current["user"] = BOB
        r = client.get("/api/repos/deploy-url/i8111alice/repo1")
        assert r.status_code == 403, r.text
        r2 = client.get("/api/repos/i8111alice/repo1/host-failure")
        assert r2.status_code == 403, r2.text
        _current["user"] = ALICE
        r3 = client.get("/api/repos/deploy-url/i8111alice/repo1")
        assert r3.status_code == 200, r3.text
        assert r3.json()["deploy_url"] == "https://example.com/deploy"
        r4 = client.get("/api/repos/i8111alice/repo1/host-failure")
        assert r4.status_code == 200, r4.text
        assert r4.json()["host_status"] == "failed"
