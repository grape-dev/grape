import hashlib

import pytest

from runtime_filter_fixtures import (
    OTHER_NAME,
    REPO_FULL,
    REPO_KEY,
    USER_ID,
    USER_NAME,
    cleanup_db,
    configure_env,
    create_cred,
    seed_db,
    user_for,
)

configure_env(__file__, "test_issue_473.db")

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

_REPO_FULL = REPO_FULL

_USER_NAME = USER_NAME
_OTHER_NAME = OTHER_NAME

_ORG_PERSONAL = 947101
_ORG_COMPANY = 947102
_ORG_REPO_OWNER = 947104


@pytest.fixture(autouse=True)
def _seed():
    seed_db("t473", _ORG_PERSONAL, _ORG_COMPANY, _ORG_REPO_OWNER)
    yield
    cleanup_db("t473", _ORG_PERSONAL, _ORG_COMPANY, _ORG_REPO_OWNER)


def _user():
    return user_for(_ORG_COMPANY)


_ENGINES = {
    "t473-worker-user": "t473-opencode",
    "t473-worker-repo": "t473-hermes",
    "t473-worker-global": "t473-codex",
    "t473-worker-bob": "t473-aishell",
}


def _create_cred(name, scope, owner_name, repo_key="", org_id=0):
    engine = _ENGINES[name]
    return create_cred(name, scope, owner_name, engine,
                       repo_key=repo_key, org_id=org_id), engine


@pytest.fixture()
def seeded_all():
    return [
        _create_cred("t473-worker-user", "user", _USER_NAME, org_id=_ORG_COMPANY),
        _create_cred("t473-worker-repo", "repo", _USER_NAME, repo_key=REPO_KEY, org_id=_ORG_REPO_OWNER),
        _create_cred("t473-worker-global", "global", "admin", org_id=_ORG_COMPANY),
        _create_cred("t473-worker-bob", "user", _OTHER_NAME, org_id=_ORG_COMPANY),
    ]


class TestRangeUser:

    def test_engines_only_own_user_scope(self, seeded_all):
        from src.domains.mgmt.routes.settings import get_agent_runtimes
        d = get_agent_runtimes(user=_user(), range="user")
        names = {rt["name"] for rt in d["runtimes"]}
        assert "t473-opencode" in names
        assert "t473-hermes" not in names, "range=user 不应含 repo scope 引擎"
        assert "t473-codex" not in names, "range=user 不应含 global 引擎"
        assert "t473-aishell" not in names, "range=user 不应含他人 user scope 引擎"

    def test_devices_only_own_user_scope(self, seeded_all):
        from src.domains.mgmt.routes.settings import get_runtime_devices
        d = get_runtime_devices(user=_user(), range="user", page=1, page_size=100)
        names = {dev["name"] for dev in d["devices"]}
        assert "t473-worker-user" in names
        assert "t473-worker-repo" not in names
        assert "t473-worker-global" not in names
        assert "t473-worker-bob" not in names


class TestRangeRepo:

    def test_engines_only_repo_scope(self, seeded_all):
        from src.domains.mgmt.routes.settings import get_agent_runtimes
        d = get_agent_runtimes(user=_user(), range="repo")
        names = {rt["name"] for rt in d["runtimes"]}
        assert names == {"t473-hermes"}, f"range=repo 应仅 repo scope 引擎: {names}"

    def test_devices_only_repo_scope(self, seeded_all):
        from src.domains.mgmt.routes.settings import get_runtime_devices
        d = get_runtime_devices(user=_user(), range="repo", page=1, page_size=100)
        names = {dev["name"] for dev in d["devices"]}
        assert names == {"t473-worker-repo"}, f"range=repo 应仅 repo scope 设备: {names}"

    def test_repo_param_narrows_to_current_repo(self, seeded_all):
        from src.domains.mgmt.routes.settings import get_agent_runtimes, get_runtime_devices
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, owner_id, repo_key, org_id, status) "
                "VALUES (?,?,?,?,?,?,?,?, 'active')",
                (hashlib.sha256(b"t473-worker-repo-b").hexdigest(), "t473-worker-repo-b", "t473-worker-repo-b",
                 "repo", _USER_NAME, "", "gitcode:songspace/other-repo", _ORG_REPO_OWNER))
            _cid = c.lastrowid
            c.execute(
                "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, healthy, "
                "scope, owner_id, org_id, status) VALUES (?,?,?,1,1,'repo',?,?,'online')",
                (_cid, "t473-codex-b", "t473-codex-b", "gitcode:songspace/other-repo", _ORG_REPO_OWNER))
            db.commit()
        d = get_agent_runtimes(user=_user(), range="repo", repo=_REPO_FULL)
        names = {rt["name"] for rt in d["runtimes"]}
        assert "t473-hermes" in names
        assert "t473-codex-b" not in names, "他仓 repo scope 引擎不应出现（#277）"
        d2 = get_runtime_devices(user=_user(), range="repo", repo=_REPO_FULL, page=1, page_size=100)
        dev_names = {dev["name"] for dev in d2["devices"]}
        assert "t473-worker-repo" in dev_names
        assert "t473-worker-repo-b" not in dev_names


class TestRangeDefault:

    def test_no_range_returns_all_visible(self, seeded_all):
        from src.domains.mgmt.routes.settings import get_agent_runtimes
        d = get_agent_runtimes(user=_user())
        names = {rt["name"] for rt in d["runtimes"]}
        assert {"t473-opencode", "t473-hermes", "t473-codex"} <= names

    def test_range_all_returns_all_visible(self, seeded_all):
        from src.domains.mgmt.routes.settings import get_agent_runtimes, get_runtime_devices
        d = get_agent_runtimes(user=_user(), range="all")
        names = {rt["name"] for rt in d["runtimes"]}
        assert {"t473-opencode", "t473-hermes", "t473-codex"} <= names
        d2 = get_runtime_devices(user=_user(), range="all", page=1, page_size=100)
        assert {"t473-worker-user", "t473-worker-repo", "t473-worker-global"} <= {x["name"] for x in d2["devices"]}


class TestRangeCombined:

    def test_range_repo_with_search(self, seeded_all):
        from src.domains.mgmt.routes.settings import get_runtime_devices
        d = get_runtime_devices(user=_user(), range="repo", q="hermes", page=1, page_size=10)
        names = {dev["name"] for dev in d["devices"]}
        assert names == {"t473-worker-repo"}
        assert d["total"] == 1

    def test_range_user_with_search_no_result(self, seeded_all):
        from src.domains.mgmt.routes.settings import get_runtime_devices, get_agent_runtimes
        d = get_runtime_devices(user=_user(), range="user", q="not-exist-keyword", page=1, page_size=10)
        assert d["devices"] == []
        assert d["total"] == 0
        r = get_agent_runtimes(user=_user(), range="user")
        assert "t473-opencode" in {rt["name"] for rt in r["runtimes"]}

    def test_range_repo_with_scope_filter_and_pagination(self, seeded_all):
        from src.domains.mgmt.routes.settings import get_runtime_devices
        d = get_runtime_devices(user=_user(), range="repo", scope="repo", page=1, page_size=1)
        assert d["total"] == 1
        assert len(d["devices"]) == 1
        assert d["devices"][0]["name"] == "t473-worker-repo"
