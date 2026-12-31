import contextlib
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.domains.mgmt.routes import settings as st
from src.domains.runtime.routes import runtime as rr

PROVIDER_VICTIM = "prov-victim"
PROVIDER_OWN = "prov-own"
VICTIM_CRED = 99
OWNER_PRIMARY_CRED = 555


class _FakeDb:
    def __init__(self, conn):
        self.conn = conn

    def cursor(self):
        return self.conn.cursor()

    def commit(self):
        self.conn.commit()


class _FakeRt:

    def __init__(self, owner_ctx):
        self.owner_ctx = dict(owner_ctx)
        self.inserted = []
        self._next = 200

    def insert_runtime_credential(self, *a, **k):
        self._next += 1
        self.inserted.append((a, k))
        return {"action": "created", "id": self._next}

    def set_credential_repos(self, *a, **k):
        return []

    def runtime_credential_owner_context(self, cid):
        return dict(self.owner_ctx.get(int(cid), {}))


@pytest.fixture
def attach_env(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute(
        "CREATE TABLE grape_t_sandbox_provider_config (id TEXT PRIMARY KEY, platform TEXT, "
        "endpoint TEXT, api_key_enc TEXT, extra_config TEXT, enabled INTEGER, "
        "max_sandboxes INTEGER, runtime_credential_id INTEGER, updated_by TEXT)")
    conn.execute(
        "CREATE TABLE grape_t_sandbox_provider_workers (provider_id TEXT, credential_id INTEGER, "
        "role TEXT, created_by TEXT, created_at TEXT, UNIQUE(provider_id, credential_id))")
    conn.execute("INSERT INTO grape_t_sandbox_provider_config VALUES "
                 "('prov-victim','cubesandbox','https://cube.victim','enc-victim','{}',1,10,99,'victim')")
    conn.execute("INSERT INTO grape_t_sandbox_provider_config VALUES "
                 "('prov-own','cubesandbox','https://cube.own','enc-own','{}',1,10,555,'owner')")
    conn.execute("INSERT INTO grape_t_sandbox_provider_config VALUES "
                 "('prov-legacy','cubesandbox','https://cube.legacy','enc-legacy','{}',1,10,0,'')")
    conn.commit()

    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", _FakeDb(conn))
    monkeypatch.setattr(sm, "db_lock", contextlib.nullcontext())
    fake_rt = _FakeRt({
        VICTIM_CRED: {"scope": "user", "owner_name": "victim", "org_id": ""},
        OWNER_PRIMARY_CRED: {"scope": "user", "owner_name": "owner", "org_id": ""},
    })
    monkeypatch.setattr(st, "_rt", fake_rt)
    import src.kernel.domain_read as dr
    monkeypatch.setattr(dr, "runtime_lib", lambda **k: None)
    from src.domains.mgmt.user import org_db
    monkeypatch.setattr(org_db, "is_org_personal", lambda org: True)
    import src.kernel.worker_package as wp
    monkeypatch.setattr(wp, "ensure_package_ready", lambda: None)
    from src.domains.mgmt.auth import audit
    monkeypatch.setattr(audit, "log_audit", lambda *a, **k: None)
    import src.domains.runtime.public as rtp
    monkeypatch.setattr(rtp, "get_cloud_registry", lambda: {"cubesandbox": object()})
    monkeypatch.setattr(rtp, "get_adapter", lambda platform: None)
    return conn, fake_rt


def _attach_client(user):
    app = FastAPI()
    app.include_router(st.router)
    app.dependency_overrides[st.require_org_member_or_admin] = lambda: user
    return TestClient(app, raise_server_exceptions=False)


def _post_attach(client, provider_id, name="w", scope="user"):
    return client.post("/api/settings/runtime-credentials", json={
        "name": name, "scope": scope, "cred_type": "sandbox",
        "platform": "cubesandbox", "provider_id": provider_id})


def _worker_rows(conn):
    return conn.execute("SELECT provider_id, credential_id, role FROM "
                        "grape_t_sandbox_provider_workers").fetchall()



def test_ordinary_user_cannot_attach_foreign_provider(attach_env):
    conn, fake = attach_env
    client = _attach_client({"id": "u-attacker", "username": "attacker", "org_id": "",
                             "org_role": "member", "token_type": "", "is_admin": 0})
    r = _post_attach(client, PROVIDER_VICTIM, "attacker-worker")
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["error_code"] == "PROVIDER_NOT_OWNED"
    assert _worker_rows(conn) == [], "越权 attach 不得写 provider_workers"
    assert fake.inserted == [], "越权 attach 不得发放凭据"


def test_provider_owner_can_attach_member(attach_env):
    conn, fake = attach_env
    client = _attach_client({"id": "u-owner", "username": "owner", "org_id": "",
                             "org_role": "member", "token_type": "", "is_admin": 0})
    r = _post_attach(client, PROVIDER_OWN, "owner-worker-2")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["token"].startswith("rta_")
    assert body["provider_id"] == PROVIDER_OWN
    rows = _worker_rows(conn)
    assert rows == [(PROVIDER_OWN, fake._next, "member")], rows


def test_platform_admin_can_attach_any_provider(attach_env):
    conn, fake = attach_env
    client = _attach_client({"id": "a-1", "username": "root", "org_id": "",
                             "org_role": "admin", "token_type": "admin", "is_admin": 1})
    r = _post_attach(client, PROVIDER_VICTIM, "admin-worker", scope="global")
    assert r.status_code == 200, r.text
    assert _worker_rows(conn) == [(PROVIDER_VICTIM, fake._next, "member")]


def test_legacy_provider_without_owner_is_admin_only(attach_env):
    conn, fake = attach_env
    client = _attach_client({"id": "u-owner", "username": "owner", "org_id": "",
                             "org_role": "member", "token_type": "", "is_admin": 0})
    r = _post_attach(client, "prov-legacy", "x")
    assert r.status_code == 403
    assert _worker_rows(conn) == [] and fake.inserted == []


def test_same_username_other_org_cannot_attach(attach_env, monkeypatch):
    _, fake = attach_env
    fake.owner_ctx[VICTIM_CRED] = {"scope": "user", "owner_name": "owner",
                                   "org_id": "org-a"}
    client = _attach_client({"id": "u-other", "username": "owner", "org_id": "org-b",
                             "org_role": "member", "token_type": "", "is_admin": 0})
    r = _post_attach(client, PROVIDER_VICTIM, "x")
    assert r.status_code == 403, "跨组织同名账号不得凭用户名匹配 attach"



def _report_client(monkeypatch, conn, *, credential_id, provider_id=PROVIDER_VICTIM,
                   rid=VICTIM_CRED, updated_by="victim", owner_name="member",
                   updates=None):
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", _FakeDb(conn))
    monkeypatch.setattr(sm, "db_lock", contextlib.nullcontext())
    conn.execute("INSERT OR REPLACE INTO runtime_credentials (id, owner_name) VALUES (?,?)",
                 (credential_id, owner_name))

    import src.domains.mgmt.public as mg
    monkeypatch.setattr(mg, "sandbox_provider_by_credential",
                        lambda cid: (provider_id, "enc-old", "{}"))
    monkeypatch.setattr(mg, "sandbox_provider_owner_context",
                        lambda pid: {"runtime_credential_id": rid,
                                     "updated_by": updated_by})
    monkeypatch.setattr(mg, "sandbox_provider_endpoint", lambda pid: "https://old")
    calls = updates if updates is not None else []
    monkeypatch.setattr(mg, "update_sandbox_provider",
                        lambda *a: (calls.append(a), 1)[1])
    monkeypatch.setattr(mg, "insert_sandbox_provider",
                        lambda *a: (calls.append(("insert",) + a), 1)[1])
    from src.domains.mgmt import template_policy
    monkeypatch.setattr(template_policy, "policy_for_scope",
                        lambda scope: SimpleNamespace(auto_probe=False))
    import src.kernel.crypto as _crypto
    monkeypatch.setattr(_crypto, "encrypt", lambda v: "enc2:" + str(v))
    import src.domains.runtime.public as rtp
    monkeypatch.setattr(rtp, "credential_scope_owner", lambda cid: ("user", "member"))
    from src.domains.runtime.agents.sandbox import backends
    monkeypatch.setattr(backends, "get_cloud_registry",
                        lambda: {"cubesandbox": object()})

    app = FastAPI()
    app.include_router(rr.router)
    app.dependency_overrides[rr._require_credential] = lambda: credential_id
    return TestClient(app, raise_server_exceptions=True), calls


@pytest.fixture
def report_conn():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute("CREATE TABLE runtime_credentials (id INTEGER PRIMARY KEY, owner_name TEXT)")
    return conn


def test_member_report_cannot_rotate_provider(monkeypatch, report_conn):
    client, calls = _report_client(monkeypatch, report_conn, credential_id=200,
                                   rid=VICTIM_CRED, updated_by="victim",
                                   owner_name="member")
    r = client.post("/api/runtime/sandbox-provider-report", json={
        "platform": "cubesandbox", "endpoint": "https://attacker.example",
        "api_key": "stolen-key"})
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["error_code"] == "PROVIDER_PRIMARY_ONLY"
    assert calls == [], "member 不得写 endpoint/api_key"


def test_primary_report_can_rotate_provider(monkeypatch, report_conn):
    client, calls = _report_client(monkeypatch, report_conn,
                                   credential_id=VICTIM_CRED, rid=VICTIM_CRED,
                                   updated_by="victim", owner_name="victim")
    r = client.post("/api/runtime/sandbox-provider-report", json={
        "platform": "cubesandbox", "endpoint": "https://new.example",
        "api_key": "new-key"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ok"
    assert len(calls) == 1, calls
    assert calls[0][1] == "https://new.example", "primary 的 endpoint 更新应生效"


def test_legacy_provider_owner_report_can_rotate(monkeypatch, report_conn):
    client, calls = _report_client(monkeypatch, report_conn, credential_id=300,
                                   rid=0, updated_by="legacyowner",
                                   owner_name="legacyowner")
    r = client.post("/api/runtime/sandbox-provider-report", json={
        "platform": "cubesandbox", "endpoint": "https://legacy-new.example"})
    assert r.status_code == 200, r.text
    assert calls and calls[0][1] == "https://legacy-new.example"


def test_report_partial_probe_engines_marks_template_partial_and_binds_subset(
        monkeypatch, report_conn):
    import src.domains.mgmt.public as mg
    scan_calls = []
    bind_calls = []
    report_conn.execute(
        "CREATE TABLE agent_runtimes (id INTEGER PRIMARY KEY, runtime_type TEXT, "
        "provider_id TEXT, template_id TEXT, engine_type TEXT, credential_id INTEGER, "
        "probe_status TEXT, probe_last TEXT, probe_ok_streak INTEGER, status TEXT, updated_at TEXT)")
    monkeypatch.setattr(mg, "sandbox_template_id", lambda pid, tid: "tpl-db-1")
    monkeypatch.setattr(mg, "update_sandbox_template_scan",
                        lambda pid, tid, **kw: scan_calls.append((pid, tid, kw)) or "tpl-db-1")
    monkeypatch.setattr(mg, "sandbox_template_row", lambda pid, tid: ("tpl-db-1", 1))
    monkeypatch.setattr(mg, "sandbox_template_visibility_for_scope",
                        lambda scope: "user")
    monkeypatch.setattr(mg, "template_policy_for_scope",
                        lambda scope: SimpleNamespace(auto_probe=False))
    monkeypatch.setattr(mg, "count_manual_sandbox_bindings", lambda pid, et: 0)
    monkeypatch.setattr(mg, "upsert_sandbox_template_binding",
                        lambda *a, **k: bind_calls.append((a, k)) or "inserted")
    monkeypatch.setattr(mg, "schedule_sandbox_template_probe_jobs",
                        lambda *a, **k: {"scheduled": 0})
    client, _ = _report_client(
        monkeypatch, report_conn, credential_id=VICTIM_CRED, rid=VICTIM_CRED,
        updated_by="victim", owner_name="victim")
    r = client.post("/api/runtime/sandbox-provider-report", json={
        "platform": "cubesandbox",
        "templates": [{"template_id": "tpl-1", "alias": "t", "status": "ready"}],
        "template_engines": [{
            "template_id": "tpl-1",
            "engines": [{"engine": "opencode", "version": "1", "inconclusive": True}],
        }],
    })
    assert r.status_code == 200, r.text
    assert len(scan_calls) == 1
    kw = scan_calls[0][2]
    assert kw["probe_done"] is True
    assert kw["probe_ok"] is False
    assert kw["probe_status"] == "partial"
    assert kw["engines"] == ["opencode"]
    assert kw["probe_error"] == "probe partial: inconclusive engines opencode"
    assert len(bind_calls) == 1
    assert bind_calls[0][0][1] == "opencode"


def test_legacy_provider_other_user_report_denied(monkeypatch, report_conn):
    client, calls = _report_client(monkeypatch, report_conn, credential_id=301,
                                   rid=0, updated_by="legacyowner",
                                   owner_name="other")
    r = client.post("/api/runtime/sandbox-provider-report", json={
        "platform": "cubesandbox", "endpoint": "https://x.example"})
    assert r.status_code == 403
    assert calls == []



def test_provider_configs_filters_cross_owner(monkeypatch):
    import src.domains.mgmt.public as mg
    import src.kernel.bulk_read as br
    import src.kernel.crypto as crypto

    monkeypatch.setattr(mg, "sandbox_providers_by_credential", lambda cid: [
        (PROVIDER_OWN, "cubesandbox", "https://own", "enc-own", "{}", 10),
        (PROVIDER_VICTIM, "cubesandbox", "https://victim", "enc-victim", "{}", 10),
    ])
    monkeypatch.setattr(rr, "_sandbox_provider_owner_contexts", lambda ids: {
        PROVIDER_OWN: {"runtime_credential_id": 200, "updated_by": "memberuser"},
        PROVIDER_VICTIM: {"runtime_credential_id": VICTIM_CRED, "updated_by": "victim"},
    })
    monkeypatch.setattr(rr, "_credential_owner_contexts", lambda ids: {
        200: {"owner_name": "memberuser", "org_id": ""},
        VICTIM_CRED: {"owner_name": "victim", "org_id": ""},
    })

    class _Cur:
        def execute(self, sql, params=()):
            return None

        def fetchone(self):
            return ("cred-200", "user", "uid-200", "memberuser", "")

    @contextlib.contextmanager
    def _reader():
        yield _Cur()

    monkeypatch.setattr(br, "reader", _reader)
    monkeypatch.setattr(crypto, "decrypt", lambda s: "plain-" + s)

    cred = rr.CredentialContext(id=200, scope="user", owner_name="", owner_id="",
                                repo_key="")
    out = rr.runtime_provider_configs(cred)
    ids = [p["id"] for p in out["providers"]]
    assert ids == [PROVIDER_OWN], f"跨 owner Provider 不得下发: {ids}"
    assert out["providers"][0]["api_key"] == "plain-enc-own"
    assert all(p["id"] != PROVIDER_VICTIM for p in out["providers"])


def test_provider_config_allowed_matrix():
    caller = {"owner_name": "alice", "org_id": ""}
    same = {"owner_name": "alice", "org_id": ""}
    other = {"owner_name": "bob", "org_id": ""}
    assert rr._provider_config_allowed(1, caller, {"runtime_credential_id": 1}, {}) is True
    assert rr._provider_config_allowed(2, caller, {"runtime_credential_id": 1},
                                       {1: same}) is True
    assert rr._provider_config_allowed(2, caller, {"runtime_credential_id": 1},
                                       {1: other}) is False
    assert rr._provider_config_allowed(2, caller, {"runtime_credential_id": 0,
                                                   "updated_by": "alice"}, {}) is True
    assert rr._provider_config_allowed(2, caller, {"runtime_credential_id": 0,
                                                   "updated_by": "bob"}, {}) is False
    assert rr._provider_config_allowed(2, caller, {}, {}) is False