import os
from datetime import datetime, timezone

import pytest

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel.session_manager import db, db_lock
from src.kernel.sandbox_uid import new_row_uid as _new_row_uid

MARK = "t6666"

_NOW = datetime.now(timezone.utc).isoformat()


def _jwt_access_token(user_id, username):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    with db_lock:
        c = db.cursor()
        c.execute("SELECT token_version FROM grape_accounts WHERE id=?", (user_id,))
        row = c.fetchone()
    return create_access_token(user_id, username, row[0] if row else 0)


def _create_user(username):
    from src.domains.mgmt.auth.grape_account_db import create_grape_account, get_grape_account_by_username
    u = get_grape_account_by_username(username)
    return u or create_grape_account(username, f"{username}@example.com", "Test123456")


def _create_admin_account(username):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM admin_accounts WHERE username=?", (username,))
        c.execute(
            "INSERT INTO admin_accounts (username, password_hash, is_super) VALUES (?,?,1)",
            (username, "x"))
        db.commit()


def _create_credential(name, owner_name):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_credentials WHERE name=?", (name,))
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status) "
            "VALUES (?,?,?,?,?,?)",
            (f"hash-{name}", name, f"{MARK}-host", "user", owner_name, "active"))
        db.commit()
        c.execute("SELECT id FROM runtime_credentials WHERE name=?", (name,))
        return int(c.fetchone()[0])


def _create_provider(platform, cred_id):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE platform=? AND runtime_credential_id=?",
                  (platform, cred_id))
        pid = _new_row_uid()
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_config (id, platform, endpoint, api_key_enc, extra_config, "
            "enabled, max_sandboxes, runtime_credential_id, updated_by) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (pid, platform, "http://sandbox.invalid", "", "{}", 1, 10, cred_id, MARK))
        db.commit()
    return pid


def _insert_template(provider_id, template_id):
    tid = _new_row_uid()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_sandbox_templates (id, name, provider_id, template_id, alias, description, "
            "engines, preinstalled, disk_size_mb, enabled, created_at, updated_at, created_by, updated_by) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, f"{template_id}-name", provider_id, template_id, "", "", "[]", "{}", 0, 1,
             _NOW, _NOW, MARK, MARK))
        db.commit()
    return tid


def _template_row(tpl_id):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT provider_id, name, template_id FROM grape_t_sandbox_templates WHERE id=?", (tpl_id,))
        return c.fetchone()


@pytest.fixture(scope="module")
def sandbox():
    username = f"{MARK}_owner"
    user = _create_user(username)
    cred_id = _create_credential(f"{MARK}-cred", username)
    pid_a = _create_provider("cube", cred_id)
    pid_b = _create_provider("devbox", cred_id)
    admin_username = f"{MARK}_admin"
    admin_user = _create_user(admin_username)
    _create_admin_account(admin_username)
    other_username = f"{MARK}_other"
    other_user = _create_user(other_username)
    other_cred_id = _create_credential(f"{MARK}-other-cred", other_username)
    pid_other = _create_provider("devbox", other_cred_id)
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {_jwt_access_token(user['id'], user['username'])}"}
    admin_headers = {"Authorization": f"Bearer {_jwt_access_token(admin_user['id'], admin_user['username'])}"}
    yield {"client": client, "headers": headers, "cred_name": f"{MARK}-cred",
           "pid_a": pid_a, "pid_b": pid_b, "pid_other": pid_other,
           "admin_headers": admin_headers}
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_sandbox_templates WHERE created_by IN (?, ?)",
                  (MARK, f"{MARK}_owner"))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE updated_by=?", (MARK,))
        c.execute("DELETE FROM runtime_credentials WHERE name IN (?, ?)",
                  (f"{MARK}-cred", f"{MARK}-other-cred"))
        c.execute("DELETE FROM admin_accounts WHERE username=?", (admin_username,))
        db.commit()


def test_create_template_persists_provider_id(sandbox):
    body = {"name": f"{MARK}-tpl", "provider_id": sandbox["pid_a"], "template_id": f"{MARK}-tid"}
    r = sandbox["client"].post("/api/settings/sandbox-templates", json=body, headers=sandbox["headers"])
    assert r.status_code == 200, r.text
    tpl_id = r.json().get("id")
    assert tpl_id, r.text

    row = _template_row(tpl_id)
    assert row is not None, "模板未落库"
    assert row[0] == sandbox["pid_a"], f"provider_id 被覆盖为 {row[0]!r}"
    assert row[1] == body["name"] and row[2] == body["template_id"], row


def test_list_templates_ignores_retired_provider_string(sandbox):
    tpl_a = _insert_template(sandbox["pid_a"], f"{MARK}-tid-a")
    tpl_b = _insert_template(sandbox["pid_b"], f"{MARK}-tid-b")
    client, headers = sandbox["client"], sandbox["headers"]

    r = client.get("/api/settings/sandbox-templates", params={"page": 1, "page_size": 100},
                   headers=headers)
    assert r.status_code == 200, r.text
    all_ids = {t["id"] for t in r.json()["templates"]}
    assert tpl_a in all_ids and tpl_b in all_ids, all_ids

    r = client.get("/api/settings/sandbox-templates", params={"provider": "cube", "page": 1, "page_size": 100},
                   headers=headers)
    assert r.status_code == 200, r.text
    ids = {t["id"] for t in r.json()["templates"]}
    assert ids == all_ids, ids

    r = client.get("/api/settings/sandbox-templates", params={"provider": f"{MARK}-absent"},
                   headers=headers)
    assert r.status_code == 200, r.text
    ids = {t["id"] for t in r.json()["templates"]}
    assert ids == all_ids, ids

    r = client.get("/api/settings/sandbox-templates", params={"provider_id": sandbox["pid_b"]},
                   headers=headers)
    assert r.status_code == 200, r.text
    ids = {t["id"] for t in r.json()["templates"]}
    assert tpl_b in ids and tpl_a not in ids, ids


def test_retired_provider_string_never_blocks_or_filters(sandbox):
    client, headers = sandbox["client"], sandbox["headers"]
    r = client.get("/api/settings/sandbox-templates",
                   params={"provider": "nonexistent-retired", "page": 1, "page_size": 100},
                   headers=headers)
    assert r.status_code == 200, r.text


def test_unknown_provider_id_is_404_for_regular_user(sandbox):
    r = sandbox["client"].get(
        "/api/settings/sandbox-templates",
        params={"provider_id": f"{MARK}-no-such-provider"},
        headers=sandbox["headers"])
    assert r.status_code == 404, r.text
    assert "PROVIDER_NOT_FOUND" in r.text


def test_cross_credential_provider_is_403_for_regular_user(sandbox):
    r = sandbox["client"].get(
        "/api/settings/sandbox-templates",
        params={"provider_id": sandbox["pid_other"]},
        headers=sandbox["headers"])
    assert r.status_code == 403, r.text
    assert "PROVIDER_NOT_VISIBLE" in r.text


def test_anonymous_template_list_is_denied(sandbox):
    r = sandbox["client"].get("/api/settings/sandbox-templates")
    assert r.status_code in (401, 403), r.text


def test_platform_admin_bypasses_template_visibility(sandbox):
    tpl_a = _insert_template(sandbox["pid_a"], f"{MARK}-tid-admin-a")
    tpl_b = _insert_template(sandbox["pid_b"], f"{MARK}-tid-admin-b")
    client, headers = sandbox["client"], sandbox["admin_headers"]

    r = client.get("/api/settings/sandbox-templates", params={"page": 1, "page_size": 200},
                   headers=headers)
    assert r.status_code == 200, r.text
    all_ids = {t["id"] for t in r.json()["templates"]}
    assert tpl_a in all_ids and tpl_b in all_ids, all_ids

    r = client.get("/api/settings/sandbox-templates",
                   params={"provider": "cube", "page": 1, "page_size": 200}, headers=headers)
    assert r.status_code == 200, r.text
    assert {t["id"] for t in r.json()["templates"]} == all_ids

    r = client.get("/api/settings/sandbox-templates",
                   params={"provider_id": f"{MARK}-no-such-provider", "page": 1, "page_size": 200},
                   headers=headers)
    assert r.status_code == 200, r.text
    assert r.json().get("total") == 0
