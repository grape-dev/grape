import hashlib

import pytest

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

_PERSONAL_ORG = 947301
_COMPANY_ORG = 947302

_USER_ID = 301
_USER_NAME = "t3167user"


@pytest.fixture(autouse=True)
def _seed():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE 't3167-%'")
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 't3167-%'")
        c.execute("DELETE FROM organization WHERE id IN (?,?)", (_PERSONAL_ORG, _COMPANY_ORG))
        c.execute("DELETE FROM grape_accounts WHERE id=?", (_USER_ID,))
        c.execute(
            "INSERT INTO organization (id, name, slug, owner_id, is_personal) VALUES (?,?,?,?,1)",
            (_PERSONAL_ORG, "t3167-personal", "t3167-personal", _USER_ID))
        c.execute(
            "INSERT INTO organization (id, name, slug, owner_id, is_personal) VALUES (?,?,?,?,0)",
            (_COMPANY_ORG, "t3167-company", "t3167-company", _USER_ID))
        c.execute("INSERT OR IGNORE INTO grape_accounts (id, username) VALUES (?,?)",
                  (_USER_ID, _USER_NAME))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE 't3167-%'")
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 't3167-%'")
        c.execute("DELETE FROM organization WHERE id IN (?,?)", (_PERSONAL_ORG, _COMPANY_ORG))
        c.execute("DELETE FROM grape_accounts WHERE id=?", (_USER_ID,))
        db.commit()


def _user(org_id):
    return {"id": _USER_ID, "username": _USER_NAME, "auth_type": "jwt", "org_id": org_id}


def _create_cred(name, engine, scope, org_id, owner_name=_USER_NAME, repo_key=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, "
            "owner_id, repo_key, org_id, status) VALUES (?,?,?,?,?,?,?,?, 'active')",
            (hashlib.sha256(name.encode()).hexdigest(), name, name, scope, owner_name, "",
             repo_key, org_id))
        cid = c.lastrowid
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, healthy, "
            "scope, owner_id, org_id, status) VALUES (?,?,?,1,1,'user','',?,'online')",
            (cid, engine, engine, org_id))
        db.commit()
        return cid




@pytest.mark.parametrize("org_id,expected", [
    (0, True),
    ("0", True),
    ("", True),
    (None, True),
    (5, False),
    ("5", False),
])
def test_org_unassigned_six_values(org_id, expected):
    from src.domains.mgmt.routes.settings import _org_unassigned
    assert _org_unassigned({"org_id": org_id}) is expected


@pytest.mark.parametrize("org_id", [" 0 ", "None", " None ", 0.0])
def test_org_unassigned_sentinel_family(org_id):
    from src.domains.mgmt.routes.settings import _org_unassigned
    assert _org_unassigned({"org_id": org_id}) is True


def test_org_unassigned_missing_key():
    from src.domains.mgmt.routes.settings import _org_unassigned
    assert _org_unassigned({}) is True


@pytest.mark.parametrize("org_id,expected", [
    (5, "5"),
    ("5", "5"),
    (" 5 ", "5"),
    (0, ""),
    ("0", ""),
    ("", ""),
    (None, ""),
])
def test_org_key_int_str_equivalence(org_id, expected):
    from src.domains.mgmt.routes.settings import _org_key
    assert _org_key({"org_id": org_id}) == expected
    assert _org_key(org_id) == expected, "裸值应可与行 dict 等价调用"




def test_personal_org_view_with_int_org_id_no_500():
    from src.domains.mgmt.routes.settings import get_agent_runtimes, get_runtime_devices
    _create_cred("t3167-personal-cred", "t3167-engine", "user", _PERSONAL_ORG)

    runtimes = get_agent_runtimes(user=_user(str(_PERSONAL_ORG)))
    assert "t3167-engine" in {rt["name"] for rt in runtimes["runtimes"]}, \
        "个人组织视图下 org_id 为 int 的引擎不应被过滤/不应 500"

    devices = get_runtime_devices(user=_user(str(_PERSONAL_ORG)), page=1, page_size=100)
    assert "t3167-personal-cred" in {d["name"] for d in devices["devices"]}, \
        "个人组织视图下 org_id 为 int 的设备不应被过滤/不应 500"


def test_personal_org_view_int_equals_str_visibility():
    from src.domains.mgmt.routes.settings import get_agent_runtimes
    _create_cred("t3167-int-cred", "t3167-engine-int", "user", _PERSONAL_ORG)
    _create_cred("t3167-str-cred", "t3167-engine-str", "user", str(_PERSONAL_ORG))

    names = {rt["name"] for rt in get_agent_runtimes(user=_user(str(_PERSONAL_ORG)))["runtimes"]}
    assert "t3167-engine-int" in names and "t3167-engine-str" in names, \
        f"int/str 型 org_id 可见性应一致: {names}"


def test_company_org_view_int_org_id_visible():
    from src.domains.mgmt.routes.settings import get_agent_runtimes, get_runtime_devices
    _create_cred("t3167-company-cred", "t3167-engine-company", "user", _COMPANY_ORG)

    runtimes = get_agent_runtimes(user=_user(str(_COMPANY_ORG)))
    assert "t3167-engine-company" in {rt["name"] for rt in runtimes["runtimes"]}

    devices = get_runtime_devices(user=_user(str(_COMPANY_ORG)), page=1, page_size=100)
    assert "t3167-company-cred" in {d["name"] for d in devices["devices"]}


def test_owner_personal_engine_visible_across_orgs():
    from src.domains.mgmt.routes.settings import get_agent_runtimes
    _create_cred("t3167-other-cred", "t3167-engine-other", "user", _PERSONAL_ORG)

    names = {rt["name"] for rt in get_agent_runtimes(user=_user(str(_COMPANY_ORG)))["runtimes"]}
    assert "t3167-engine-other" in names, "属主应能看到自己的个人引擎"
    stranger = {"id": 999, "username": "stranger", "auth_type": "jwt",
                "org_id": str(_COMPANY_ORG)}
    names_stranger = {rt["name"] for rt in
                      get_agent_runtimes(user=stranger)["runtimes"]}
    assert "t3167-engine-other" not in names_stranger, "其他人的个人引擎不可见"
