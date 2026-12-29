import os
import sys
import hashlib

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_473.db"))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_PORT", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD", "DEVOPS_DB_NAME"):
    os.environ.pop(_k, None)

import pytest

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

_ORG_PERSONAL = 947101
_ORG_COMPANY = 947102
_ORG_REPO_OWNER = 947104

_USER_ID = 87
_USER_NAME = "songspace"
_OTHER_NAME = "bob"


@pytest.fixture(autouse=True)
def _seed():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 't473f-%'")
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE 't473f-%'")
        c.execute("DELETE FROM organization WHERE id IN (?,?,?)", (_ORG_PERSONAL, _ORG_COMPANY, _ORG_REPO_OWNER))
        c.execute("DELETE FROM grape_accounts WHERE id IN (?,?)", (_USER_ID, 88))
        c.execute(
            "INSERT INTO organization (id, name, slug, owner_id, is_personal) VALUES (?,?,?,?,1)",
            (_ORG_PERSONAL, "t473-songspace", "t473-songspace", _USER_ID))
        c.execute(
            "INSERT INTO organization (id, name, slug, owner_id, is_personal) VALUES (?,?,?,?,0)",
            (_ORG_COMPANY, "t473-company", "t473-company", _USER_ID))
        c.execute("INSERT OR IGNORE INTO grape_accounts (id, username) VALUES (?,?)", (_USER_ID, _USER_NAME))
        c.execute("INSERT OR IGNORE INTO grape_accounts (id, username) VALUES (?,?)", (88, _OTHER_NAME))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 't473f-%'")
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE 't473f-%'")
        c.execute("DELETE FROM organization WHERE id IN (?,?,?)", (_ORG_PERSONAL, _ORG_COMPANY, _ORG_REPO_OWNER))
        c.execute("DELETE FROM grape_accounts WHERE id IN (?,?)", (_USER_ID, 88))
        db.commit()


def _user():
    return {"id": _USER_ID, "username": _USER_NAME, "auth_type": "jwt", "org_id": _ORG_PERSONAL}


def _mk_local_engine(name, owner_id):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, healthy, "
            "scope, owner_id, org_id, status, host_name) VALUES (0,?,?,1,1,'global',?,?, 'online', ?)",
            (name, name, owner_id, 0, "t473f-host"))
        db.commit()
        return c.lastrowid


class TestRangeUserLocalEngine:

    def test_own_local_engine_visible_in_user_range(self):
        _mk_local_engine("t473f-opencode", _USER_NAME)
        from src.domains.mgmt.routes.settings import get_agent_runtimes, get_runtime_devices
        d = get_agent_runtimes(user=_user(), range="user")
        names = {rt["name"] for rt in d["runtimes"]}
        assert "t473f-opencode" in names, f"本人本机引擎应可见: {names}"
        d2 = get_runtime_devices(user=_user(), range="user", page=1, page_size=100)
        local_rts = [r["name"] for dev in d2["devices"] for r in dev.get("runtimes", [])]
        assert "t473f-opencode" in local_rts, f"Workers 本机设备应含本人本机引擎: {local_rts}"

    def test_other_user_local_engine_hidden_in_user_range(self):
        _mk_local_engine("t473f-aishell", _OTHER_NAME)
        from src.domains.mgmt.routes.settings import get_agent_runtimes, get_runtime_devices
        d = get_agent_runtimes(user=_user(), range="user")
        names = {rt["name"] for rt in d["runtimes"]}
        assert "t473f-aishell" not in names, f"他人本机引擎不应出现在个人范围: {names}"
        d2 = get_runtime_devices(user=_user(), range="user", page=1, page_size=100)
        local_rts = [r["name"] for dev in d2["devices"] for r in dev.get("runtimes", [])]
        assert "t473f-aishell" not in local_rts

    def test_unowned_local_engine_not_in_user_range(self):
        rid = _mk_local_engine("t473f-hermes", "")
        from src.domains.mgmt.routes.settings import get_agent_runtimes
        d = get_agent_runtimes(user=_user(), range="user")
        names = {rt["name"] for rt in d["runtimes"]}
        assert "t473f-hermes" not in names, "无主本机引擎不应误入个人范围"
        d2 = get_agent_runtimes(user=_user(), range="all")
        assert "t473f-hermes" in {rt["name"] for rt in d2["runtimes"]}, "全量口径下无主本机引擎应仍可见"


class TestRangeInvalidValue:

    @pytest.fixture()
    def client(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.api.deps import (get_current_user, get_current_user_or_api_key,
                                  require_org_member_or_platform_admin)
        user = _user()
        app.dependency_overrides[get_current_user] = lambda: user
        app.dependency_overrides[get_current_user_or_api_key] = lambda: user
        app.dependency_overrides[require_org_member_or_platform_admin] = lambda: {
            **user, "org_role": "owner"}
        yield TestClient(app)
        app.dependency_overrides.clear()

    @pytest.mark.parametrize("bad", ["typo", "ALL", "users"])
    def test_invalid_range_returns_422(self, client, bad):
        resp = client.get("/api/settings/agent-runtimes", params={"range": bad})
        assert resp.status_code == 422, f"非法 range 应 422 而非静默回落全量: {resp.status_code}"
        resp2 = client.get("/api/settings/runtime-devices", params={"range": bad})
        assert resp2.status_code == 422, f"runtime-devices 非法 range 应 422: {resp2.status_code}"

    def test_valid_ranges_not_rejected(self, client):
        _mk_local_engine("t473f-opencode", _USER_NAME)
        for good in ("user", "repo", "all", ""):
            resp = client.get("/api/settings/agent-runtimes", params={"range": good})
            assert resp.status_code == 200, f"range={good!r} 合法值不应被拒: {resp.status_code}"
        resp2 = client.get("/api/settings/runtime-devices", params={"range": "user"})
        assert resp2.status_code == 200
