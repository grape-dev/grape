import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.domains.mgmt.auth import grape_account_db
from src.domains.mgmt.routes.settings import router as settings_router
from src.kernel.auth_sdk.jwt_utils import create_access_token
from src.kernel.session_manager import db, db_lock

ADMIN_NAME = "i8163_admin"
USER_NAME = "i8163_user"
REFRESH_PATHS = (
    "/api/settings/agent-runtimes/refresh",
    "/api/settings/backend-agents/refresh",
)


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(settings_router)
    return TestClient(app)


@pytest.fixture(autouse=True)
def _cleanup():
    def _wipe():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM admin_accounts WHERE username=?", (ADMIN_NAME,))
            c.execute("DELETE FROM grape_accounts WHERE username=?", (USER_NAME,))
            db.commit()

    _wipe()
    yield
    _wipe()


@pytest.fixture
def probe_calls(monkeypatch):
    calls = []

    def _probe():
        calls.append(True)
        return {"probed": [], "installed": []}

    monkeypatch.setattr(
        "src.domains.mgmt.user.local_runtimes.probe_and_persist_local_runtimes", _probe)
    monkeypatch.setattr(
        "src.domains.runtime.engine.engine_select.disable_recognize_local_engine",
        lambda *a, **k: False)
    return calls


def _ordinary_user_token():
    account = grape_account_db.create_grape_account(USER_NAME, None, "pw")
    return create_access_token(
        str(account["id"]), USER_NAME, grape_account_db.get_token_version(str(account["id"])))


def _admin_token():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO admin_accounts (username, password_hash, is_super, token_version) "
            "VALUES (?, 'x', 1, 0)", (ADMIN_NAME,))
        aid = c.lastrowid
        db.commit()
    return create_access_token(str(aid), ADMIN_NAME, 0, role="admin")


@pytest.mark.parametrize("path", REFRESH_PATHS)
def test_ordinary_user_refresh_forbidden_without_probe(client, probe_calls, path):
    token = _ordinary_user_token()
    r = client.post(path, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 403, r.text
    assert probe_calls == [], f"{path} must not trigger probe"


@pytest.mark.parametrize("path", REFRESH_PATHS)
def test_admin_refresh_allowed_and_probes(client, probe_calls, path):
    token = _admin_token()
    r = client.post(path, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    assert r.json() == {"runtimes": []}, r.json()
    assert len(probe_calls) == 1, f"{path} must trigger probe once"
