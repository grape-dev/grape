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
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {_jwt_access_token(user['id'], user['username'])}"}
    yield {"client": client, "headers": headers, "cred_name": f"{MARK}-cred",
           "pid_a": pid_a, "pid_b": pid_b}
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_sandbox_templates WHERE created_by IN (?, ?)",
                  (MARK, f"{MARK}_owner"))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE updated_by=?", (MARK,))
        c.execute("DELETE FROM runtime_credentials WHERE name=?", (f"{MARK}-cred",))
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


def test_list_templates_filters_by_provider_string(sandbox):
    tpl_a = _insert_template(sandbox["pid_a"], f"{MARK}-tid-a")
    tpl_b = _insert_template(sandbox["pid_b"], f"{MARK}-tid-b")
    client, headers = sandbox["client"], sandbox["headers"]

    r = client.get("/api/settings/sandbox-templates", params={"provider": "cube", "page": 1, "page_size": 100},
                   headers=headers)
    assert r.status_code == 200, r.text
    ids = {t["id"] for t in r.json()["templates"]}
    assert tpl_a in ids and tpl_b not in ids, ids

    r = client.get("/api/settings/sandbox-templates", params={"provider": sandbox["cred_name"]},
                   headers=headers)
    assert r.status_code == 200, r.text
    ids = {t["id"] for t in r.json()["templates"]}
    assert tpl_a in ids and tpl_b in ids, ids

    r = client.get("/api/settings/sandbox-templates", params={"provider": f"{MARK}-absent"}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["templates"] == [], r.text

    r = client.get("/api/settings/sandbox-templates", params={"provider_id": sandbox["pid_b"]}, headers=headers)
    assert r.status_code == 200, r.text
    ids = {t["id"] for t in r.json()["templates"]}
    assert tpl_b in ids and tpl_a not in ids, ids
