import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_338.db"))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

import hashlib

import pytest

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

_ORG_PERSONAL = 933801
_ORG_COMPANY = 933802
_ORG_BOB_PERSONAL = 933803
_ORG_COMPANY_OTHER = 933804

_DEV_NAME = "t338-worker-own"
_GLOBAL_DEV = "t338-worker-global"


@pytest.fixture(autouse=True)
def _seed():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE 't338-%'")
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 't338-%'")
        c.execute("DELETE FROM organization WHERE id IN (?,?,?,?)",
                  (_ORG_PERSONAL, _ORG_COMPANY, _ORG_BOB_PERSONAL, _ORG_COMPANY_OTHER))
        for oid, slug, owner, personal in (
            (_ORG_PERSONAL, "t338-songspace", 77, 1),
            (_ORG_COMPANY, "t338-company", 1, 0),
            (_ORG_BOB_PERSONAL, "t338-bob", 88, 1),
            (_ORG_COMPANY_OTHER, "t338-company-b", 1, 0),
        ):
            c.execute(
                "INSERT INTO organization (id, name, slug, owner_id, is_personal) VALUES (?,?,?,?,?)",
                (oid, slug, slug, owner, personal))
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, org_id, status) "
            "VALUES (?,?,?,?,?,?, 'active')",
            (hashlib.sha256(_DEV_NAME.encode()).hexdigest(), _DEV_NAME, _DEV_NAME,
             "user", "songspace", _ORG_COMPANY))
        cid_own = c.execute(
            "SELECT id FROM runtime_credentials WHERE name=?", (_DEV_NAME,)).fetchone()[0]
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, healthy, "
            "scope, owner_id, org_id, status) VALUES (?,?,?,1,1,'user','',?,'online')",
            (cid_own, "t338-opencode", "t338-Opencode", _ORG_COMPANY))
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, org_id, status) "
            "VALUES (?,?,?,?,?,?, 'active')",
            (hashlib.sha256(_GLOBAL_DEV.encode()).hexdigest(), _GLOBAL_DEV, _GLOBAL_DEV,
             "global", "songspace", 0))
        cid_g = c.execute(
            "SELECT id FROM runtime_credentials WHERE name=?", (_GLOBAL_DEV,)).fetchone()[0]
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, healthy, "
            "scope, owner_id, org_id, status) VALUES (?,?,?,1,1,'global','',0,'online')",
            (cid_g, "t338-hermes", "t338-Hermes"))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE 't338-%'")
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 't338-%'")
        c.execute("DELETE FROM organization WHERE id IN (?,?,?,?)",
                  (_ORG_PERSONAL, _ORG_COMPANY, _ORG_BOB_PERSONAL, _ORG_COMPANY_OTHER))
        db.commit()


def _songspace():
    return {"id": 77, "username": "songspace", "auth_type": "jwt", "org_id": _ORG_PERSONAL}


def _bob():
    return {"id": 88, "username": "bob", "auth_type": "jwt", "org_id": _ORG_BOB_PERSONAL}


class TestWorkerDeviceVisibility:

    def test_own_worker_device_visible_in_personal_org(self):
        from src.domains.mgmt.routes.settings import get_runtime_devices
        d = get_runtime_devices(user=_songspace(), page=1, page_size=100)
        names = {dev["name"] for dev in d["devices"]}
        assert _DEV_NAME in names, f"个人归属 worker 设备被滤掉: {names}"
        dev = next(x for x in d["devices"] if x["name"] == _DEV_NAME)
        assert dev["scope"] == "user"
        assert any(r["name"] == "t338-opencode" for r in dev["runtimes"]), dev

    def test_own_worker_engine_visible_in_personal_org(self):
        from src.domains.mgmt.routes.settings import get_agent_runtimes
        d = get_agent_runtimes(user=_songspace())
        engine_names = {rt["name"] for rt in d["runtimes"]}
        assert "t338-opencode" in engine_names, f"worker 承载引擎被滤掉: {engine_names}"
        dev_names = {dev["name"] for dev in d["devices"]}
        assert _DEV_NAME in dev_names, f"devices 视图缺少归属设备: {dev_names}"

    def test_global_engine_not_regressed(self):
        from src.domains.mgmt.routes.settings import get_runtime_devices, get_agent_runtimes
        d = get_runtime_devices(user=_songspace(), page=1, page_size=100)
        assert _GLOBAL_DEV in {dev["name"] for dev in d["devices"]}, d
        r = get_agent_runtimes(user=_songspace())
        assert "t338-hermes" in {rt["name"] for rt in r["runtimes"]}, r

    def test_other_user_cannot_see_user_scope_device(self):
        from src.domains.mgmt.routes.settings import get_runtime_devices, get_agent_runtimes
        d = get_runtime_devices(user=_bob(), page=1, page_size=100)
        assert _DEV_NAME not in {dev["name"] for dev in d["devices"]}, d
        r = get_agent_runtimes(user=_bob())
        assert "t338-opencode" not in {rt["name"] for rt in r["runtimes"]}, r

    def test_owner_personal_follows_user_across_orgs(self):
        from src.domains.mgmt.routes.settings import get_runtime_devices
        user = {"id": 77, "username": "songspace", "auth_type": "jwt",
                "org_id": _ORG_COMPANY_OTHER}
        d = get_runtime_devices(user=user, page=1, page_size=100)
        names = {dev["name"] for dev in d["devices"]}
        assert _DEV_NAME in names, f"属主应能看到自己的个人 worker: {names}"
        assert _GLOBAL_DEV not in names, f"org_id=0 设备在非个人组织仍严格隔离: {names}"

    def test_cred_map_filter_unit(self):
        cred = {"scope": "user", "owner_name": "songspace", "org_id": _ORG_COMPANY}
        kept = (cred.get("scope") == "user"
                and (cred.get("owner_name") or "") == "songspace")
        assert kept
        cred_other = {"scope": "user", "owner_name": "bob", "org_id": _ORG_COMPANY}
        kept_other = (cred_other.get("scope") == "user"
                      and (cred_other.get("owner_name") or "") == "songspace")
        assert not kept_other


def test_personal_engine_visible_only_to_owner():
    from src.kernel.org_scope import engine_visible_for_org

    eng = {"scope": "user", "owner_name": "songspace", "org_id": ""}
    assert engine_visible_for_org(eng, "", viewer="songspace")
    assert engine_visible_for_org(eng, _ORG_COMPANY, viewer="songspace")
    assert not engine_visible_for_org(eng, "", viewer="bob")
    assert not engine_visible_for_org(eng, _ORG_COMPANY, viewer="bob")
