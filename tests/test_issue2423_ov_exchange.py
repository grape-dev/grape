import json
import os
import sys
import uuid

import pytest
from fastapi.testclient import TestClient

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.api.main import app
from src.kernel.auth_sdk import auth_token
from src.domains.mgmt.user import db as user_db
from src.domains.mgmt.auth import grape_account_db
from src.kernel.session_manager import db, db_lock

client = TestClient(app)

PLUGIN = "test-ov-plugin"
MARKER_PLUGIN = "test-marker-plugin"
OV_BASE = "http://ov.test"
REPO_KEY = "gitcode:testowner/myrepo"
ORG_ID = 0


def _manifest(name=PLUGIN):
    return {
        "name": name,
        "version": "0.0.1",
        "display_name": "测试 OV 插件",
        "schema_version": "1.0",
        "adapters": [{
            "type": "http", "transport": "http", "name": "rest",
            "base_url": OV_BASE,
            "auth": {"credential": "ov_api_key", "inject": "header:X-API-Key"},
            "compat": {"engines": ["opencode", "codearts", "codex", "hermes", "dsh", "hwcloud"]},
        }],
        "credentials": [{
            "name": "ov_api_key", "key": "ov_api_key", "type": "api_key",
            "required": True, "inject": "header:X-API-Key",
            "scope": ["coding", "qa", "sre"], "expiry": "none",
        }],
        "commands": [
            {"name": "health", "level": "read",
             "adapters": {"rest": {"method": "GET", "path": "/health"}},
             "params": {}, "timeout": 10},
        ],
    }


def _marker_manifest():
    m = _manifest(MARKER_PLUGIN)
    m["adapters"][0]["auth"] = {"credential": "team_ov_key", "inject": "header:X-API-Key"}
    m["credentials"] = [{
        "name": "team_ov_key", "key": "team_ov_key", "type": "api_key",
        "managed": "org_cell",
        "required": True, "inject": "header:X-API-Key",
    }]
    return m


@pytest.fixture()
def ov_mock(monkeypatch):
    from urllib.parse import urlsplit

    from src.domains.mgmt.plugin_runner import adapters as runner_adapters
    from src.kernel.endpoint_guard import PinnedTarget

    calls = []

    def fake_target(url, *, operation="call_http", span=None):
        parts = urlsplit(url)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        return PinnedTarget(
            url=url, scheme=parts.scheme, host=parts.hostname or "",
            port=parts.port or (443 if parts.scheme == "https" else 80),
            netloc=parts.netloc, pinned_ip="127.0.0.1", request_path=path)

    def fake_pinned_request(target, method, *, path=None, headers=None, body=None, **kw):
        calls.append({"method": method, "url": getattr(target, "url", ""),
                      "headers": dict(headers or {})})
        return 200, {}, json.dumps({"status": "ok"}).encode("utf-8")

    monkeypatch.setattr(runner_adapters, "_plugin_target", fake_target)
    monkeypatch.setattr(runner_adapters, "_pinned_request", fake_pinned_request)
    return calls


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("PLUGIN_ALLOWED_BASE_URLS", OV_BASE)
    monkeypatch.setenv("PLUGIN_SNAPSHOT_PLUGINS", PLUGIN)
    yield


@pytest.fixture(autouse=True)
def _clean():
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_plugin WHERE name=?", (PLUGIN,))
        c.execute("DELETE FROM grape_t_plugin WHERE name=?", (MARKER_PLUGIN,))
        c.execute("DELETE FROM grape_t_plugin_call_logs WHERE plugin=?", (PLUGIN,))
        c.execute("DELETE FROM session_api_tokens WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM user_credentials WHERE provider=?", (f"plugin:{PLUGIN}",))
        c.execute("DELETE FROM user_credentials WHERE provider=?", (f"plugin:{MARKER_PLUGIN}",))
        c.execute("DELETE FROM grape_t_ov_credential_cells WHERE org_id=?", (ORG_ID,))
        c.execute("DELETE FROM grape_t_ov_credential_cell_revocations WHERE org_id=?", (ORG_ID,))
        for uid in _user_ids():
            c.execute("DELETE FROM grape_t_ov_credential_cells WHERE user_id=?", (uid,))
            c.execute("DELETE FROM grape_t_ov_credential_cell_revocations WHERE user_id=?", (uid,))
            c.execute("DELETE FROM grape_t_plugin_credential_vault WHERE owner_id=?", (str(uid),))
            c.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
        for rk in _ORG_TEST_REPOS:
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
        _ORG_TEST_REPOS.clear()
        db.commit()


_owners = []


def _mk_user(prefix: str) -> dict:
    user = grape_account_db.create_grape_account(f"{prefix}_{uuid.uuid4().hex[:8]}",
                                                 email=None, password="pw")
    _owners.append(user["id"])
    return user


def _user_ids():
    return _owners


def _market_upsert(manifest=None):
    with db_lock:
        m = manifest or _manifest()
        db.cursor().execute("DELETE FROM grape_t_plugin WHERE name=?", (m["name"],))
        db.cursor().execute(
            "INSERT INTO grape_t_plugin (id, name, version, display_name, description, manifest, "
            "manifest_hash, category_id, author, like_count, object_key, content_hash, "
            "namespace_owner, scope, owner_id, created_by, status, certification, org_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (uuid.uuid4().hex, m["name"], "0.0.1", m["name"], "", json.dumps(m, ensure_ascii=False),
             uuid.uuid4().hex, 0, "tester", 0, "", "", "", "user", 1, 1, "active", "none", 0))
        db.commit()


def _tk(user):
    return auth_token.issue_session_token(
        session_key=f"ovx-{uuid.uuid4().hex[:8]}", repo_key=REPO_KEY,
        agent_type="coding", user_id=user["id"])


def _tk_repo(user, repo_key):
    return auth_token.issue_session_token(
        session_key=f"ovx-{uuid.uuid4().hex[:8]}", repo_key=repo_key,
        agent_type="coding", user_id=user["id"])


_ORG_TEST_REPOS = []


def _add_managed_repo(repo_key, org_id):
    owner, name = repo_key.split(":", 1)[1].rsplit("/", 1)
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, org_id) "
            "VALUES (?,?,?,?,?)", (repo_key, owner, name, f"{owner}/{name}", org_id))
        db.commit()
    _ORG_TEST_REPOS.append(repo_key)


def _exec(tk, command="health", plugin=PLUGIN):
    return client.post(f"/api/plugins/{plugin}/exec", json={"command": command},
                       headers={"Authorization": f"Bearer {tk}"})



def test_cell_only_credential_exchange(ov_mock):
    from src.domains.mgmt.auth.credential_cell import put_cell
    user = _mk_user("ovxc")
    _market_upsert()
    put_cell(user["id"], user["id"], ORG_ID, "cell-key-1")
    r = _exec(_tk(user))
    assert r.status_code == 200, r.text
    assert ov_mock and ov_mock[0]["headers"].get("X-API-Key") == "cell-key-1"
    assert "cell-key-1" not in r.text


def test_cell_takes_priority_over_user_credentials(ov_mock):
    from src.domains.mgmt.auth.credential_cell import put_cell
    user = _mk_user("ovxp")
    _market_upsert()
    user_db.set_credential(user["id"], f"plugin:{PLUGIN}", {"ov_api_key": "legacy-key"})
    put_cell(user["id"], user["id"], ORG_ID, "cell-key-2")
    r = _exec(_tk(user))
    assert r.status_code == 200, r.text
    assert ov_mock[0]["headers"].get("X-API-Key") == "cell-key-2"


def test_user_credentials_fallback_still_works(ov_mock):
    user = _mk_user("ovxf")
    _market_upsert()
    user_db.set_credential(user["id"], f"plugin:{PLUGIN}", {"ov_api_key": "legacy-key-3"})
    r = _exec(_tk(user))
    assert r.status_code == 200, r.text
    assert ov_mock[0]["headers"].get("X-API-Key") == "legacy-key-3"


def test_two_users_identity_isolation(ov_mock):
    from src.domains.mgmt.auth.credential_cell import put_cell
    u1 = _mk_user("ovxi1")
    u2 = _mk_user("ovxi2")
    _market_upsert()
    put_cell(u1["id"], u1["id"], ORG_ID, "ov-key-u1")
    put_cell(u2["id"], u2["id"], ORG_ID, "ov-key-u2")
    _exec(_tk(u1))
    assert ov_mock[0]["headers"].get("X-API-Key") == "ov-key-u1"
    _exec(_tk(u2))
    assert ov_mock[1]["headers"].get("X-API-Key") == "ov-key-u2"


def test_revoked_credential_no_resurrect(ov_mock):
    from src.domains.mgmt.auth.credential_cell import put_cell, revoke_cell
    user = _mk_user("ovxr")
    _market_upsert()
    put_cell(user["id"], user["id"], ORG_ID, "ov-key-r")
    tk = _tk(user)
    r = _exec(tk)
    assert r.status_code == 200, r.text
    assert revoke_cell(user["id"], ORG_ID) is True
    r2 = _exec(tk)
    assert r2.status_code == 400, r2.text
    assert "PLUGIN_CREDENTIAL_MISSING" in r2.text
    assert len(ov_mock) == 1


def test_revoked_cell_blocks_legacy_fallback(ov_mock):
    from src.domains.mgmt.auth.credential_cell import put_cell, revoke_cell
    user = _mk_user("ovxrl")
    _market_upsert()
    user_db.set_credential(user["id"], f"plugin:{PLUGIN}", {"ov_api_key": "legacy-key-r"})
    put_cell(user["id"], user["id"], ORG_ID, "cell-key-r")
    tk = _tk(user)
    r = _exec(tk)
    assert r.status_code == 200, r.text
    assert ov_mock[0]["headers"].get("X-API-Key") == "cell-key-r"
    assert revoke_cell(user["id"], ORG_ID) is True
    r2 = _exec(tk)
    assert r2.status_code == 400, r2.text
    assert "PLUGIN_CREDENTIAL_MISSING" in r2.text
    assert "吊销" in r2.text
    assert len(ov_mock) == 1
    put_cell(user["id"], user["id"], ORG_ID, "cell-key-r2")
    r3 = _exec(tk)
    assert r3.status_code == 200, r3.text
    assert ov_mock[1]["headers"].get("X-API-Key") == "cell-key-r2"


def test_manifest_marker_dispatches_cell_credential(ov_mock):
    from src.domains.mgmt.auth.credential_cell import put_cell
    user = _mk_user("ovxm")
    _market_upsert(_marker_manifest())
    put_cell(user["id"], user["id"], ORG_ID, "marker-cell-key")
    r = _exec(_tk(user), plugin=MARKER_PLUGIN)
    assert r.status_code == 200, r.text
    assert ov_mock[0]["headers"].get("X-API-Key") == "marker-cell-key"
    assert "marker-cell-key" not in r.text



OV2_BASE = "http://ov-2.test"
OV_EVIL_BASE = "http://ov-evil.test"


def test_cell_base_url_routes_exec_to_cell_instance(monkeypatch, ov_mock):
    from src.domains.mgmt.auth.credential_cell import put_cell
    monkeypatch.setenv("PLUGIN_ALLOWED_BASE_URLS", f"{OV_BASE},{OV2_BASE}")
    user = _mk_user("ovx2544a")
    _market_upsert()
    put_cell(user["id"], user["id"], ORG_ID, "cell-key-2544", base_url=OV2_BASE)
    r = _exec(_tk(user))
    assert r.status_code == 200, r.text
    assert ov_mock and ov_mock[0]["url"] == OV2_BASE + "/health"
    assert not any(c["url"].startswith(OV_BASE + "/") for c in ov_mock)
    assert ov_mock[0]["headers"].get("X-API-Key") == "cell-key-2544"


def test_no_cell_keeps_manifest_base_url(ov_mock):
    user = _mk_user("ovx2544b")
    _market_upsert()
    user_db.set_credential(user["id"], f"plugin:{PLUGIN}", {"ov_api_key": "legacy-2544"})
    r = _exec(_tk(user))
    assert r.status_code == 200, r.text
    assert ov_mock and ov_mock[0]["url"] == OV_BASE + "/health"


def test_cell_empty_base_url_falls_back_to_manifest(ov_mock):
    from src.domains.mgmt.auth.credential_cell import put_cell
    user = _mk_user("ovx2544c")
    _market_upsert()
    put_cell(user["id"], user["id"], ORG_ID, "cell-key-2544-empty", base_url="")
    r = _exec(_tk(user))
    assert r.status_code == 200, r.text
    assert ov_mock and ov_mock[0]["url"] == OV_BASE + "/health"
    assert ov_mock[0]["headers"].get("X-API-Key") == "cell-key-2544-empty"


def test_cell_base_url_not_whitelisted_403(monkeypatch, ov_mock):
    from src.domains.mgmt.auth.credential_cell import put_cell
    monkeypatch.setenv("PLUGIN_ALLOWED_BASE_URLS", OV_BASE)
    user = _mk_user("ovx2544d")
    _market_upsert()
    put_cell(user["id"], user["id"], ORG_ID, "cell-key-2544-evil", base_url=OV_EVIL_BASE)
    r = _exec(_tk(user))
    assert r.status_code == 403, r.text
    assert "PLUGIN_BASE_URL_BLOCKED" in r.text
    assert "凭据格子" in r.text
    assert not ov_mock


def test_cell_base_url_whitelist_unset_still_503(monkeypatch, ov_mock):
    from src.domains.mgmt.auth.credential_cell import put_cell
    monkeypatch.delenv("PLUGIN_ALLOWED_BASE_URLS", raising=False)
    user = _mk_user("ovx2544e")
    _market_upsert()
    put_cell(user["id"], user["id"], ORG_ID, "cell-key-2544-unset", base_url=OV2_BASE)
    r = _exec(_tk(user))
    assert r.status_code == 503, r.text
    assert "PLUGIN_WHITELIST_UNSET" in r.text
    assert not ov_mock



ORG2_ID, ORG4_ID, ORG5_ID = 101, 104, 105
ORG2_REPO = "gitcode:org-two/repo-a"
ORG5_REPO = "gitcode:org-five/repo-b"
OV3_BASE = "http://ov-3.test"


def test_exec_resolves_cell_by_task_org(monkeypatch, ov_mock):
    from src.domains.mgmt.auth.credential_cell import put_cell
    monkeypatch.setenv("PLUGIN_ALLOWED_BASE_URLS", f"{OV_BASE},{OV3_BASE},{OV_EVIL_BASE}")
    user = _mk_user("ovxorg")
    _market_upsert()
    _add_managed_repo(ORG2_REPO, ORG2_ID)
    put_cell(user["id"], user["id"], ORG2_ID, "org2-key", base_url=OV3_BASE)
    put_cell(user["id"], user["id"], ORG4_ID, "org4-key", base_url=OV_EVIL_BASE)
    r = _exec(_tk_repo(user, ORG2_REPO))
    assert r.status_code == 200, r.text
    assert ov_mock and ov_mock[0]["headers"].get("X-API-Key") == "org2-key"
    assert ov_mock[0]["url"] == OV3_BASE + "/health"
    assert not any(c["url"].startswith(OV_EVIL_BASE + "/") for c in ov_mock)
    assert "org4-key" not in r.text


def test_exec_org_without_cell_no_cross_org_borrow(monkeypatch, ov_mock):
    from src.domains.mgmt.auth.credential_cell import put_cell
    monkeypatch.setenv("PLUGIN_ALLOWED_BASE_URLS", f"{OV_BASE},{OV_EVIL_BASE}")
    user = _mk_user("ovxnb")
    _market_upsert()
    _add_managed_repo(ORG5_REPO, ORG5_ID)
    put_cell(user["id"], user["id"], ORG4_ID, "org4-key-nb", base_url=OV_EVIL_BASE)
    r = _exec(_tk_repo(user, ORG5_REPO))
    assert r.status_code == 400, r.text
    assert "PLUGIN_CREDENTIAL_MISSING" in r.text
    assert not ov_mock


def test_exec_no_org_mapping_keeps_latest_cell(ov_mock):
    from src.domains.mgmt.auth.credential_cell import put_cell
    user = _mk_user("ovxnm")
    _market_upsert()
    put_cell(user["id"], user["id"], ORG2_ID, "org2-key-nm")
    put_cell(user["id"], user["id"], ORG4_ID, "org4-key-nm")
    r = _exec(_tk(user))
    assert r.status_code == 200, r.text
    assert ov_mock and ov_mock[0]["headers"].get("X-API-Key") == "org4-key-nm"


def test_missing_credential_precedes_whitelist_errors(monkeypatch, ov_mock):
    user = _mk_user("ovxpo")
    _market_upsert()
    monkeypatch.delenv("PLUGIN_ALLOWED_BASE_URLS", raising=False)
    r1 = _exec(_tk(user))
    assert r1.status_code == 400, r1.text
    assert "PLUGIN_CREDENTIAL_MISSING" in r1.text
    monkeypatch.setenv("PLUGIN_ALLOWED_BASE_URLS", "http://not-in-list.test")
    r2 = _exec(_tk(user))
    assert r2.status_code == 400, r2.text
    assert "PLUGIN_CREDENTIAL_MISSING" in r2.text
    assert not ov_mock
