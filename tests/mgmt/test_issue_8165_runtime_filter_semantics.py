import pytest

from runtime_filter_fixtures import (
    REPO_KEY,
    USER_ID,
    USER_NAME,
    OTHER_NAME,
    cleanup_db,
    configure_env,
    create_cred,
    create_local,
    seed_db,
    user_for,
)

configure_env(__file__, "test_issue_8165.db")

from src.api.db_setup import init_database

init_database()

_USER_NAME = USER_NAME
_OTHER_NAME = OTHER_NAME

_ORG_PERSONAL = 816501
_ORG_COMPANY = 816502
_ORG_REPO_OWNER = 816504


@pytest.fixture(autouse=True)
def _seed():
    seed_db("t8165", _ORG_PERSONAL, _ORG_COMPANY, _ORG_REPO_OWNER)
    yield
    cleanup_db("t8165", _ORG_PERSONAL, _ORG_COMPANY, _ORG_REPO_OWNER)


def _user():
    return user_for(_ORG_COMPANY)


def _create_cred(name, scope, owner_name, engine, repo_key="", org_id=0, device_name=None):
    return create_cred(name, scope, owner_name, engine, device_name=device_name,
                       repo_key=repo_key, org_id=org_id)


def _create_local(engine, owner_name, org_id):
    create_local(engine, owner_name, org_id)


@pytest.fixture()
def seeded_all():
    _create_cred("t8165-worker-user", "user", _USER_NAME, "t8165-atomcode", org_id=_ORG_COMPANY)
    _create_cred("t8165-worker-repo", "repo", _USER_NAME, "t8165-hermes",
                 repo_key=REPO_KEY, org_id=_ORG_REPO_OWNER)
    _create_cred("t8165-worker-global", "global", "admin", "t8165-codex", org_id=_ORG_COMPANY)
    _create_cred("t8165-worker-bob", "user", _OTHER_NAME, "t8165-opencode", org_id=_ORG_COMPANY)
    _create_local("t8165-local-codearts", _USER_NAME, _ORG_COMPANY)


def _names(result):
    return {rt["name"] for rt in result["runtimes"]}


class TestDefaultRangeVisibility:

    def test_default_range_matches_range_all_and_keeps_user_scope(self, seeded_all):
        from src.domains.mgmt.routes.settings import get_agent_runtimes
        default_result = get_agent_runtimes(user=_user())
        all_result = get_agent_runtimes(user=_user(), range="all")
        assert _names(default_result) == _names(all_result)
        assert "t8165-atomcode" in _names(default_result)
        assert default_result["total"] == 4
        assert default_result["coverage"]["visible_total"] == 4
        assert default_result["coverage"]["matched_total"] == 4
        assert default_result["coverage"]["filtered_out"] == 0
        assert default_result["coverage"]["by_scope"]["user"] == 1
        assert default_result["coverage"]["matched_by_scope"]["user"] == 1

    def test_range_user_and_repo_semantics_unchanged(self, seeded_all):
        from src.domains.mgmt.routes.settings import get_agent_runtimes
        user_result = get_agent_runtimes(user=_user(), range="user")
        assert _names(user_result) == {"t8165-atomcode", "t8165-local-codearts"}
        repo_result = get_agent_runtimes(user=_user(), range="repo")
        assert _names(repo_result) == {"t8165-hermes"}

    def test_range_invalid_raises_422(self, seeded_all):
        from typing import cast
        from fastapi import HTTPException
        from src.domains.mgmt.routes.settings import RTRange, get_agent_runtimes
        with pytest.raises(HTTPException) as exc:
            get_agent_runtimes(user=_user(), range=cast(RTRange, "global"))
        assert exc.value.status_code == 422


class TestScopeFilter:

    def test_scope_all_returns_full_visible_set(self, seeded_all):
        from src.domains.mgmt.routes.settings import get_agent_runtimes
        result = get_agent_runtimes(user=_user(), scope="all")
        assert _names(result) == {"t8165-atomcode", "t8165-hermes",
                                  "t8165-codex", "t8165-local-codearts"}
        assert result["total"] == 4
        assert result["coverage"]["scope"] == "all"
        assert result["coverage"]["matched_total"] == 4

    def test_scope_specific_values_filter_exactly(self, seeded_all):
        from src.domains.mgmt.routes.settings import get_agent_runtimes
        assert _names(get_agent_runtimes(user=_user(), scope="user")) == {"t8165-atomcode"}
        assert _names(get_agent_runtimes(user=_user(), scope="repo")) == {"t8165-hermes"}
        assert _names(get_agent_runtimes(user=_user(), scope="global")) == {"t8165-codex"}
        assert _names(get_agent_runtimes(user=_user(), scope="local")) == {"t8165-local-codearts"}

    def test_scope_unknown_raises_422(self, seeded_all):
        from fastapi import HTTPException
        from src.domains.mgmt.routes.settings import get_agent_runtimes
        with pytest.raises(HTTPException) as exc:
            get_agent_runtimes(user=_user(), scope="bogus")
        assert exc.value.status_code == 422

    def test_scope_all_combined_with_range_and_type(self, seeded_all):
        from src.domains.mgmt.routes.settings import get_agent_runtimes
        result = get_agent_runtimes(user=_user(), scope="all", range="all", type="atomcode")
        assert _names(result) == {"t8165-atomcode"}
        assert result["runtimes"][0]["page_type"] == "atomcode"
        assert result["coverage"]["matched_total"] == 1
        assert result["coverage"]["filtered_out"] == 3
        assert result["coverage"]["matched_by_scope"]["user"] == 1

    def test_default_type_filter_keeps_user_scope_row(self, seeded_all):
        from src.domains.mgmt.routes.settings import get_agent_runtimes
        default_result = get_agent_runtimes(user=_user(), type="atomcode")
        all_result = get_agent_runtimes(user=_user(), range="all", type="atomcode")
        assert _names(default_result) == {"t8165-atomcode"}
        assert _names(all_result) == {"t8165-atomcode"}
        assert default_result["runtimes"][0]["page_type"] == "atomcode"

    def test_scope_filters_devices_with_runtimes(self, seeded_all):
        from src.domains.mgmt.routes.settings import get_agent_runtimes
        result = get_agent_runtimes(user=_user(), scope="user")
        assert {d["name"] for d in result["devices"]} == {"t8165-worker-user"}


class TestCoverageDedupe:

    def test_coverage_counts_post_dedupe_rows(self):
        from src.domains.mgmt.routes.settings import get_agent_runtimes
        _create_cred("t8165-dup-a", "user", _USER_NAME, "t8165-atomcode",
                     device_name="t8165-shared-device", org_id=_ORG_COMPANY)
        _create_cred("t8165-dup-b", "user", _USER_NAME, "t8165-atomcode",
                     device_name="t8165-shared-device", org_id=_ORG_COMPANY)
        result = get_agent_runtimes(user=_user())
        assert result["total"] == 1
        assert result["coverage"]["visible_total"] == 1
        assert result["coverage"]["matched_total"] == 1
        assert result["coverage"]["filtered_out"] == 0
        assert result["coverage"]["by_scope"]["user"] == 1


class TestDevicesScope:

    def test_devices_scope_all_and_default(self, seeded_all):
        from src.domains.mgmt.routes.settings import get_runtime_devices
        default_result = get_runtime_devices(user=_user(), page=1, page_size=100)
        all_result = get_runtime_devices(user=_user(), scope="all", page=1, page_size=100)
        default_names = {d["name"] for d in default_result["devices"]}
        all_names = {d["name"] for d in all_result["devices"]}
        assert default_names == all_names
        assert {"t8165-worker-user", "t8165-worker-repo", "t8165-worker-global"} <= all_names
        assert "t8165-worker-bob" not in all_names
        assert all_result["coverage"]["visible_total"] == 4
        assert all_result["coverage"]["matched_total"] == 4

    def test_devices_scope_specific_and_unknown(self, seeded_all):
        from fastapi import HTTPException
        from src.domains.mgmt.routes.settings import get_runtime_devices
        assert {d["name"] for d in get_runtime_devices(
            user=_user(), scope="user", page=1, page_size=100)["devices"]} == {"t8165-worker-user"}
        assert {d["name"] for d in get_runtime_devices(
            user=_user(), scope="repo", page=1, page_size=100)["devices"]} == {"t8165-worker-repo"}
        assert {d["name"] for d in get_runtime_devices(
            user=_user(), scope="global", page=1, page_size=100)["devices"]} == {"t8165-worker-global"}
        with pytest.raises(HTTPException) as exc:
            get_runtime_devices(user=_user(), scope="bogus", page=1, page_size=100)
        assert exc.value.status_code == 422
