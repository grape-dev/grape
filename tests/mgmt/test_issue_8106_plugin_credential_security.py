import json
import os
import sys
import uuid

import pytest
from fastapi.testclient import TestClient

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.api.main import app
from src.domains.mgmt.auth import grape_account_db
from src.kernel.auth_sdk.jwt_utils import create_access_token
from src.kernel.session_manager import db, db_lock

client = TestClient(app)
_marker = uuid.uuid4().hex[:8]
_users = []


def _mk_user(prefix: str):
    user = grape_account_db.create_grape_account(
        f"{prefix}_{_marker}", email=None, password="pw")
    _users.append(user)
    return user


def _headers(user: dict):
    return {"Authorization": "Bearer " + create_access_token(
        user["id"], user["username"], user.get("token_version") or 0)}


def _cleanup():
    uids = [str(u["id"]) for u in _users]
    with db_lock:
        c = db.cursor()
        for uid in uids:
            c.execute(
                "DELETE FROM grape_t_plugin_config_overlays"
                " WHERE scope='personal' AND scope_key=?", (uid,))
            c.execute(
                "DELETE FROM grape_t_plugin_credential_vault WHERE owner_id=?",
                (f"personal:{uid}",))
            c.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
        db.commit()


def test_vault_encrypts_and_enforces_ownership():
    from src.domains.mgmt.auth.credential_crypto import is_ciphertext
    from src.domains.mgmt.auth.vault import CredentialVault

    vault = CredentialVault()
    owner = f"personal:{uuid.uuid4().hex[:8]}"
    plugin = f"plugin-{uuid.uuid4().hex[:8]}"
    handle = vault.put_secret(plugin, "API_KEY", "sk-secret-8106", owner_id=owner)
    ref = handle.rsplit("/", 1)[-1]
    try:
        with db_lock:
            row = db.execute(
                "SELECT secret FROM grape_t_plugin_credential_vault WHERE ref=?",
                (ref,)).fetchone()
        assert row and "sk-secret-8106" not in str(row[0])
        assert is_ciphertext(row[0])
        assert vault.get_secret(
            handle, expected_owner_id=owner, expected_plugin_id=plugin) == "sk-secret-8106"
        assert vault.get_secret(
            handle, expected_owner_id="other", expected_plugin_id=plugin) is None
        assert vault.get_secret(
            handle, expected_owner_id=owner, expected_plugin_id="other") is None
    finally:
        with db_lock:
            db.execute("DELETE FROM grape_t_plugin_credential_vault WHERE ref=?", (ref,))
            db.commit()


def test_vault_migrates_legacy_plaintext_on_read():
    from src.domains.mgmt.auth.credential_crypto import is_ciphertext
    from src.domains.mgmt.auth.vault import CredentialVault

    ref = uuid.uuid4().hex
    try:
        with db_lock:
            db.execute(
                "INSERT INTO grape_t_plugin_credential_vault"
                " (id, ref, plugin_id, name, secret, owner_id) VALUES (?,?,?,?,?,?)",
                (uuid.uuid4().hex, ref, "legacy-plugin", "API_KEY",
                 "legacy-plain-8106", "legacy-owner"))
            db.commit()
        vault = CredentialVault()
        assert vault.get_secret(
            f"vault://cred/{ref}", expected_owner_id="legacy-owner",
            expected_plugin_id="legacy-plugin") == "legacy-plain-8106"
        with db_lock:
            row = db.execute(
                "SELECT secret FROM grape_t_plugin_credential_vault WHERE ref=?",
                (ref,)).fetchone()
        assert row and is_ciphertext(row[0]) and "legacy-plain-8106" not in row[0]
    finally:
        with db_lock:
            db.execute("DELETE FROM grape_t_plugin_credential_vault WHERE ref=?", (ref,))
            db.commit()


def test_put_and_get_config_use_handles_and_mask():
    user = _mk_user("cfg")
    other = _mk_user("cfgo")
    plugin = f"plugin-{uuid.uuid4().hex[:8]}"
    r = client.put(
        f"/api/plugins/{plugin}/config",
        json={"config": {"API_KEY": "sk-config-8106", "mode": "fast"}},
        headers=_headers(user))
    assert r.status_code == 200, r.text
    assert "sk-config-8106" not in r.text
    assert r.json()["config"]["API_KEY"] == "***"
    with db_lock:
        row = db.execute(
            "SELECT id, config_json FROM grape_t_plugin_config_overlays"
            " WHERE scope='personal' AND scope_key=? AND plugin_id=?",
            (str(user["id"]), plugin)).fetchone()
    assert row
    assert row[0] and uuid.UUID(row[0])
    stored = json.loads(row[1])
    assert stored["API_KEY"].startswith("vault://cred/")
    assert "sk-config-8106" not in row[1]
    assert stored["mode"] == "fast"

    r2 = client.get(f"/api/plugins/{plugin}/config", headers=_headers(user))
    assert r2.status_code == 200, r2.text
    assert "sk-config-8106" not in r2.text
    assert r2.json()["config"]["API_KEY"] == "***"

    handle_before = stored["API_KEY"]
    r_echo = client.put(
        f"/api/plugins/{plugin}/config",
        json={"config": {**r2.json()["config"], "mode": "stable"}},
        headers=_headers(user))
    assert r_echo.status_code == 200, r_echo.text
    with db_lock:
        erow = db.execute(
            "SELECT config_json FROM grape_t_plugin_config_overlays"
            " WHERE scope='personal' AND scope_key=? AND plugin_id=?",
            (str(user["id"]), plugin)).fetchone()
    echoed = json.loads(erow[0])
    assert echoed["API_KEY"] == handle_before
    assert echoed["mode"] == "stable"
    from src.domains.mgmt.auth.vault import CredentialVault
    assert CredentialVault().get_secret(
        handle_before, expected_owner_id=f"personal:{user['id']}",
        expected_plugin_id=plugin) == "sk-config-8106"

    other_handle = None
    r_other = client.put(
        f"/api/plugins/{plugin}/config",
        json={"config": {"API_KEY": "sk-other-8106"}},
        headers=_headers(other))
    assert r_other.status_code == 200, r_other.text
    with db_lock:
        orow = db.execute(
            "SELECT config_json FROM grape_t_plugin_config_overlays"
            " WHERE scope='personal' AND scope_key=? AND plugin_id=?",
            (str(other["id"]), plugin)).fetchone()
    other_handle = json.loads(orow[0])["API_KEY"]

    r3 = client.put(
        f"/api/plugins/{plugin}/config",
        json={"config": {"API_KEY": other_handle}},
        headers=_headers(user))
    assert r3.status_code in (400, 403), r3.text


def test_overlay_plaintext_migration_encrypts_credentials():
    from src.domains.mgmt.auth.vault import CredentialVault
    from src.domains.mgmt.plugin_config.engine import migrate_plaintext_overlay_secrets
    from src.kernel.id_gen import uuid7_str

    row_id = uuid7_str()
    scope_key = f"legacy-{uuid.uuid4().hex[:8]}"
    plugin = f"plugin-{uuid.uuid4().hex[:8]}"
    legacy = {"API_KEY": "legacy-overlay-8106", "mode": "fast"}
    try:
        with db_lock:
            db.execute(
                "INSERT INTO grape_t_plugin_config_overlays"
                " (id, scope, scope_key, plugin_id, config_json, updated_by)"
                " VALUES (?,?,?,?,?,?)",
                (row_id, "personal", scope_key, plugin,
                 json.dumps(legacy), "legacy"))
            db.commit()

        dry = migrate_plaintext_overlay_secrets(dry_run=True)
        assert dry["dry_run"] is True
        assert dry["pending"] >= 1
        with db_lock:
            unchanged = db.execute(
                "SELECT config_json FROM grape_t_plugin_config_overlays WHERE id=?",
                (row_id,)).fetchone()
        assert "legacy-overlay-8106" in unchanged[0]

        report = migrate_plaintext_overlay_secrets()
        assert report["encrypted"] >= 1
        with db_lock:
            row = db.execute(
                "SELECT config_json FROM grape_t_plugin_config_overlays WHERE id=?",
                (row_id,)).fetchone()
        migrated = json.loads(row[0])
        assert "legacy-overlay-8106" not in row[0]
        assert migrated["mode"] == "fast"
        assert migrated["API_KEY"].startswith("vault://cred/")
        assert CredentialVault().get_secret(
            migrated["API_KEY"], expected_owner_id=f"personal:{scope_key}",
            expected_plugin_id=plugin) == "legacy-overlay-8106"

        again = migrate_plaintext_overlay_secrets()
        assert again["encrypted"] == 0
        with db_lock:
            row2 = db.execute(
                "SELECT config_json FROM grape_t_plugin_config_overlays WHERE id=?",
                (row_id,)).fetchone()
        assert json.loads(row2[0])["API_KEY"] == migrated["API_KEY"]
    finally:
        with db_lock:
            db.execute(
                "DELETE FROM grape_t_plugin_config_overlays WHERE id=?", (row_id,))
            db.execute(
                "DELETE FROM grape_t_plugin_credential_vault WHERE owner_id=?",
                (f"personal:{scope_key}",))
            db.commit()


def test_cross_tenant_org_cell_handle_rejected():
    from src.domains.mgmt.auth.credential_cell import put_cell, revoke_cell

    owner = _mk_user("cellown")
    attacker = _mk_user("cellatk")
    cell = put_cell(owner["id"], owner["id"], 0, "ov-key-8106")
    handle = "vault://cred/" + cell["vault_ref"]
    try:
        r = client.put(
            "/api/plugins/openviking/config",
            json={"config": {"ov_api_key": handle}},
            headers=_headers(attacker))
        assert r.status_code == 403, r.text
        with db_lock:
            row = db.execute(
                "SELECT config_json FROM grape_t_plugin_config_overlays"
                " WHERE scope='personal' AND scope_key=? AND plugin_id='openviking'",
                (str(attacker["id"]),)).fetchone()
        assert row is None or handle not in row[0]
    finally:
        revoke_cell(owner["id"], 0)
        with db_lock:
            c = db.cursor()
            c.execute(
                "DELETE FROM grape_t_ov_credential_cell_revocations WHERE user_id=?",
                (owner["id"],))
            c.execute(
                "DELETE FROM grape_t_plugin_config_overlays"
                " WHERE scope='personal' AND scope_key=? AND plugin_id='openviking'",
                (str(attacker["id"]),))
            for u in (owner, attacker):
                c.execute("DELETE FROM grape_accounts WHERE id=?", (u["id"],))
            db.commit()


def test_child_env_is_whitelisted(monkeypatch):
    from src.domains.mgmt.plugin_runner.adapters import _child_env

    monkeypatch.setenv("JWT_SECRET", "jwt")
    monkeypatch.setenv("ADMIN_JWT_SECRET", "admin")
    monkeypatch.setenv("GRAPE_SERVICE_SECRET", "svc")
    monkeypatch.setenv("GRAPE_CREDENTIAL_KEYS", "k1:abc")
    monkeypatch.setenv("DEVOPS_DB_PASSWORD", "dbpw")
    env = _child_env({"INJECTED": "1"})
    for name in ("JWT_SECRET", "ADMIN_JWT_SECRET", "GRAPE_SERVICE_SECRET",
                 "GRAPE_CREDENTIAL_KEYS", "DEVOPS_DB_PASSWORD"):
        assert name not in env
    assert env["INJECTED"] == "1"
    assert env.get("PATH")


def test_venv_rejects_extra_index_and_vcs(tmp_path):
    from src.domains.mgmt.plugin_runner.errors import VenvError
    from src.domains.mgmt.plugin_runner.venv import ensure_plugin_venv

    for content in ("requests\n--extra-index-url https://evil.test/simple\n",
                    "git+https://evil.test/pkg.git#egg=pkg\n",
                    "pkg @ https://evil.test/pkg.tar.gz\n"):
        pdir = tmp_path / uuid.uuid4().hex
        pdir.mkdir()
        (pdir / "requirements.txt").write_text(content, encoding="utf-8")
        with pytest.raises(VenvError):
            ensure_plugin_venv(pdir)


def test_venv_pip_install_uses_binary_only_and_isolated_env(monkeypatch, tmp_path):
    from src.domains.mgmt.plugin_runner import venv as venv_mod

    seen = []

    def fake_run(argv, **kwargs):
        seen.append((argv, kwargs))

        class _P:
            returncode = 0
            stdout = ""
            stderr = ""
        return _P()

    monkeypatch.setattr(venv_mod.subprocess, "run", fake_run)
    pdir = tmp_path / "plugin"
    pdir.mkdir()
    (pdir / "requirements.txt").write_text("requests==2.31.0\n", encoding="utf-8")

    def fake_venv_python(_):
        py = pdir / ".venv" / "bin" / "python"
        py.parent.mkdir(parents=True, exist_ok=True)
        py.write_text("", encoding="utf-8")
        return str(py)

    monkeypatch.setattr(venv_mod, "venv_python", fake_venv_python)
    monkeypatch.setattr(venv_mod, "ensure_plugin_venv", venv_mod.ensure_plugin_venv)
    monkeypatch.setenv("JWT_SECRET", "jwt")
    result = venv_mod.ensure_plugin_venv(pdir)
    assert result
    pip_calls = [x for x in seen if "-m" in x[0] and "pip" in x[0]]
    assert pip_calls
    argv, kwargs = pip_calls[0]
    assert "--only-binary=:all:" in argv
    assert "--isolated" in argv
    env = kwargs.get("env") or {}
    assert "JWT_SECRET" not in env
    assert kwargs.get("cwd") == str(pdir.resolve())


def teardown_module():
    _cleanup()