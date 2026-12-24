import os
import sys
import hashlib

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_371.db"))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_PORT", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD", "DEVOPS_DB_NAME"):
    os.environ.pop(_k, None)

import pytest

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

_ORG_PERSONAL = 937101
_ORG_COMPANY = 937102
_ORG_COMPANY_OTHER = 937103
_ORG_REPO_OWNER = 937104

_USER_ID = 77
_USER_NAME = "songspace"
_REPO_FULL = "songspace/blog-team"
_REPO_KEY = "gitcode:songspace/blog-team"


@pytest.fixture(autouse=True)
def _seed():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE 't371-%'")
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 't371-%'")
        c.execute("DELETE FROM organization WHERE id IN (?,?,?,?,?)",
                  (_ORG_PERSONAL, _ORG_COMPANY, _ORG_COMPANY_OTHER, _ORG_REPO_OWNER, 0))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (_REPO_KEY,))
        c.execute("DELETE FROM grape_accounts WHERE id=?", (_USER_ID,))
        c.execute("DELETE FROM user_repos WHERE user_id=?", (_USER_ID,))
        for oid, slug, owner, personal in (
            (_ORG_PERSONAL, "t371-songspace", _USER_ID, 1),
            (_ORG_COMPANY, "t371-company", 1, 0),
            (_ORG_COMPANY_OTHER, "t371-company-b", 1, 0),
            (_ORG_REPO_OWNER, "t371-repo-org", 1, 0),
        ):
            c.execute(
                "INSERT INTO organization (id, name, slug, owner_id, is_personal) VALUES (?,?,?,?,?)",
                (oid, slug, slug, owner, personal))
        c.execute(
            "INSERT OR IGNORE INTO grape_accounts (id, username) VALUES (?,?)",
            (_USER_ID, _USER_NAME))
        c.execute("INSERT OR REPLACE INTO user_repos (user_id, repo_key, is_join) "
                  "VALUES (?,?,1)", (_USER_ID, _REPO_KEY))
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, org_id) "
            "VALUES (?,?,?,?,?)",
            (_REPO_KEY, _USER_NAME, "blog-team", _REPO_FULL, _ORG_REPO_OWNER))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE 't371-%'")
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 't371-%'")
        c.execute("DELETE FROM organization WHERE id IN (?,?,?,?,?)",
                  (_ORG_PERSONAL, _ORG_COMPANY, _ORG_COMPANY_OTHER, _ORG_REPO_OWNER, 0))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (_REPO_KEY,))
        c.execute("DELETE FROM grape_accounts WHERE id=?", (_USER_ID,))
        c.execute("DELETE FROM user_repos WHERE user_id=?", (_USER_ID,))
        db.commit()


def _user_in_company():
    return {"id": _USER_ID, "username": _USER_NAME, "auth_type": "jwt", "org_id": _ORG_COMPANY}


def _user_in_personal():
    return {"id": _USER_ID, "username": _USER_NAME, "auth_type": "jwt", "org_id": _ORG_PERSONAL}


def _create_user_scope_cred(name="t371-worker-user"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, owner_id, org_id, status) "
            "VALUES (?,?,?,?,?,?,?, 'active')",
            (hashlib.sha256(name.encode()).hexdigest(), name, name,
             "user", _USER_NAME, "", _ORG_COMPANY))
        cid = c.lastrowid
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, healthy, "
            "scope, owner_id, org_id, status) VALUES (?,?,?,1,1,'user','',?,'online')",
            (cid, "t371-opencode", "t371-Opencode", _ORG_COMPANY))
        db.commit()
        return cid


def _create_repo_scope_cred(name="t371-worker-repo", org_id=None):
    if org_id is None:
        org_id = _ORG_REPO_OWNER
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, owner_id, repo_key, org_id, status) "
            "VALUES (?,?,?,?,?,?,?,?, 'active')",
            (hashlib.sha256(name.encode()).hexdigest(), name, name,
             "repo", _USER_NAME, _REPO_KEY, _REPO_KEY, org_id))
        cid = c.lastrowid
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, healthy, "
            "scope, owner_id, org_id, status) VALUES (?,?,?,1,1,'repo',?,?,'online')",
            (cid, "t371-hermes", "t371-Hermes", _REPO_KEY, org_id))
        db.commit()
        return cid


def _get_cred_row(cid):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT scope, owner_id, org_id, repo_key FROM runtime_credentials WHERE id=?", (cid,))
        r = c.fetchone()
        return {"scope": r[0], "owner_id": r[1] or "", "org_id": r[2] or 0, "repo_key": r[3] or ""} if r else None


class TestChangeCredentialScopeSyncsOrgId:

    def test_user_to_repo_syncs_org_id_to_repo_org(self):
        from src.domains.mgmt.routes.settings import change_credential_scope, CredScopeBody
        cid = _create_user_scope_cred()
        assert _get_cred_row(cid)["org_id"] == _ORG_COMPANY
        change_credential_scope(cid, CredScopeBody(scope="repo", repo_key=_REPO_FULL), user=_user_in_company())
        row = _get_cred_row(cid)
        assert row["scope"] == "repo"
        assert row["repo_key"] == _REPO_KEY
        assert row["org_id"] == _ORG_REPO_OWNER, f"org_id 应同步为仓库所属组织，实际={row['org_id']}"
        assert row["owner_id"] == _REPO_KEY, f"repo scope owner_id 应为 repo_key，实际={row['owner_id']}"

    def test_repo_to_user_syncs_org_id_to_operator_org(self):
        from src.domains.mgmt.routes.settings import change_credential_scope, CredScopeBody
        cid = _create_repo_scope_cred()
        assert _get_cred_row(cid)["org_id"] == _ORG_REPO_OWNER
        change_credential_scope(cid, CredScopeBody(scope="user"), user=_user_in_company())
        row = _get_cred_row(cid)
        assert row["scope"] == "user"
        assert row["org_id"] == _ORG_COMPANY, f"user scope org_id 应对齐到操作组织({_ORG_COMPANY})，实际={row['org_id']}"
        assert row["owner_id"] == "", f"user scope owner_id 应清空，实际={row['owner_id']}"

    def test_repo_scope_owner_id_not_wiped(self):
        from src.domains.mgmt.routes.settings import change_credential_scope, CredScopeBody
        cid = _create_user_scope_cred()
        change_credential_scope(cid, CredScopeBody(scope="repo", repo_key=_REPO_FULL), user=_user_in_company())
        row = _get_cred_row(cid)
        assert row["owner_id"] == _REPO_KEY, "repo scope owner_id 不应被清空"

    def test_scope_change_updates_engine_rows(self):
        from src.domains.mgmt.routes.settings import change_credential_scope, CredScopeBody
        cid = _create_user_scope_cred()
        with db_lock:
            c = db.cursor()
            before = c.execute(
                "SELECT COUNT(*) FROM agent_runtimes WHERE credential_id=?", (cid,)).fetchone()[0]
            assert before == 1
        change_credential_scope(cid, CredScopeBody(scope="repo", repo_key=_REPO_FULL), user=_user_in_company())
        with db_lock:
            c = db.cursor()
            after = c.execute(
                "SELECT COUNT(*), scope FROM agent_runtimes WHERE credential_id=? GROUP BY scope", (cid,)).fetchone()
            assert after[0] == 1, f"切换后引擎行应保留，实际 {after[0]} 行"
            assert after[1] == "repo", f"引擎 scope 应为 repo，实际 {after[1]}"


class TestRepoScopeVisibleInNonPersonalOrg:

    def test_repo_scope_engine_visible_in_non_personal_org(self):
        from src.domains.mgmt.routes.settings import get_agent_runtimes
        _create_repo_scope_cred()
        d = get_agent_runtimes(user=_user_in_company())
        engine_names = {rt["name"] for rt in d["runtimes"]}
        assert "t371-hermes" in engine_names, f"repo scope 引擎在非个人组织视图应可见: {engine_names}"

    def test_repo_scope_device_visible_in_non_personal_org(self):
        from src.domains.mgmt.routes.settings import get_runtime_devices
        _create_repo_scope_cred()
        d = get_runtime_devices(user=_user_in_company(), page=1, page_size=100)
        names = {dev["name"] for dev in d["devices"]}
        assert "t371-worker-repo" in names, f"repo scope 设备在非个人组织视图应可见: {names}"

    def test_repo_scope_visible_after_scope_change(self):
        from src.domains.mgmt.routes.settings import change_credential_scope, CredScopeBody, get_agent_runtimes, get_runtime_devices
        cid = _create_user_scope_cred()
        d_before = get_agent_runtimes(user=_user_in_company())
        assert "t371-opencode" in {rt["name"] for rt in d_before["runtimes"]}
        change_credential_scope(cid, CredScopeBody(scope="repo", repo_key=_REPO_FULL), user=_user_in_company())
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, healthy, "
                "scope, owner_id, org_id, status) VALUES (?,?,?,1,1,'repo',?,?,'online')",
                (cid, "t371-hermes", "t371-Hermes", _REPO_KEY, _ORG_REPO_OWNER))
            db.commit()
        d_after = get_agent_runtimes(user=_user_in_company())
        assert "t371-hermes" in {rt["name"] for rt in d_after["runtimes"]}, \
            "切换为仓库级后 Workers 设备页引擎应可见"
        d_dev = get_runtime_devices(user=_user_in_company(), page=1, page_size=100)
        assert "t371-worker-user" in {dev["name"] for dev in d_dev["devices"]}, \
            "切换为仓库级后设备卡片应可见"
        dev = next(x for x in d_dev["devices"] if x["name"] == "t371-worker-user")
        assert dev["scope"] == "repo", f"设备 scope 应为 repo，实际={dev['scope']}"


class TestRegression338PersonalOrgVisibility:

    def test_own_user_worker_visible_in_personal_org(self):
        from src.domains.mgmt.routes.settings import get_runtime_devices, get_agent_runtimes
        _create_user_scope_cred()
        d = get_runtime_devices(user=_user_in_personal(), page=1, page_size=100)
        assert "t371-worker-user" in {dev["name"] for dev in d["devices"]}, d
        r = get_agent_runtimes(user=_user_in_personal())
        assert "t371-opencode" in {rt["name"] for rt in r["runtimes"]}, r


class TestIssue430RepoScopeVisibleInPersonalOrg:

    def test_repo_scope_device_visible_in_personal_org(self):
        from src.domains.mgmt.routes.settings import get_runtime_devices
        _create_repo_scope_cred()
        d = get_runtime_devices(user=_user_in_personal(), page=1, page_size=100)
        names = {dev["name"] for dev in d["devices"]}
        assert "t371-worker-repo" in names, f"repo scope 设备在个人组织视图应可见: {names}"

    def test_non_member_cannot_see_repo_scope_in_personal_org(self):
        from src.domains.mgmt.routes.settings import get_runtime_devices
        _create_repo_scope_cred()
        user_other = {"id": 88, "username": "bob", "auth_type": "jwt", "org_id": _ORG_PERSONAL}
        d = get_runtime_devices(user=user_other, page=1, page_size=100)
        assert "t371-worker-repo" not in {dev["name"] for dev in d["devices"]}, \
            "非仓库成员不应通过 repo scope 豁免看到设备"


class TestRegression277RepoIsolation:

    def test_repo_scope_isolated_by_repo_filter(self):
        from src.domains.mgmt.routes.settings import _make_visible_credential_fn
        user_repos = {"songspace/repo-a"}
        vis = _make_visible_credential_fn(_USER_NAME, user_repos, repo_filter="songspace/repo-a")
        cid = 999
        assert vis(cid, "repo", _USER_NAME, "gitcode:songspace/repo-b") is False
        assert vis(cid, "repo", _USER_NAME, "gitcode:songspace/repo-a") is True

    def test_non_member_cannot_see_repo_scope_device(self):
        from src.domains.mgmt.routes.settings import get_runtime_devices
        _create_repo_scope_cred()
        user_other = {"id": 88, "username": "bob", "auth_type": "jwt", "org_id": _ORG_COMPANY_OTHER}
        d = get_runtime_devices(user=user_other, page=1, page_size=100)
        assert "t371-worker-repo" not in {dev["name"] for dev in d["devices"]}, \
            "非仓库成员不应看到 repo scope 设备"

    def test_owner_personal_engine_follows_user_across_orgs(self):
        from src.domains.mgmt.routes.settings import get_agent_runtimes
        _create_user_scope_cred()
        user_b = {"id": _USER_ID, "username": _USER_NAME, "auth_type": "jwt", "org_id": _ORG_COMPANY_OTHER}
        d = get_agent_runtimes(user=user_b)
        assert "t371-opencode" in {rt["name"] for rt in d["runtimes"]}, \
            "属主应能看到自己的个人引擎"
        stranger = {"id": 99, "username": "stranger", "auth_type": "jwt",
                    "org_id": _ORG_COMPANY_OTHER}
        d_stranger = get_agent_runtimes(user=stranger)
        assert "t371-opencode" not in {rt["name"] for rt in d_stranger["runtimes"]}, \
            "其他人的个人引擎不可见"
