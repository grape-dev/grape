
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest
from fastapi import HTTPException

from src.kernel.session_manager import db, db_lock

ORG = "org6981"
OTHER_ORG = "org6981other"
MEMBER_UID = "6981m"
OUTSIDER_UID = "6981o"
COLLAB_UID = "6981c"

MEMBER_EMPTY_REPO = "gitcode:org6981/member-empty"
MEMBER_SECOND_REPO = "gitcode:org6981/member-second"
FOREIGN_REPO = "gitcode:org6981other/foreign"
COLLAB_REPO = "gitcode:org6981/collab"
ALL_KEYS = (MEMBER_EMPTY_REPO, MEMBER_SECOND_REPO, FOREIGN_REPO, COLLAB_REPO)


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup

    db_setup.init_database()


def _wipe():
    with db_lock:
        c = db.cursor()
        for rk in ALL_KEYS:
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            c.execute("DELETE FROM user_repos WHERE repo_key=?", (rk,))
        c.execute("DELETE FROM org_member WHERE org_id IN (?,?)", (ORG, OTHER_ORG))
        c.execute("DELETE FROM organization WHERE id IN (?,?)", (ORG, OTHER_ORG))
        db.commit()


def _seed_org(org_id):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO organization (id, name, slug, owner_id, is_personal)"
            " VALUES (?,?,?,?,0)", (org_id, org_id, org_id, MEMBER_UID))
        db.commit()


def _seed_managed(repo_key, owner, name, org_id):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos"
            " (repo_key, repo_owner, repo_name, full_name, org_id)"
            " VALUES (?,?,?,?,?)", (repo_key, owner, name, f"{owner}/{name}", org_id))
        db.commit()


def _seed_member(org_id, user_id, role="member"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO org_member (org_id, user_id, role) VALUES (?,?,?)",
            (org_id, user_id, role))
        db.commit()


def _seed_user_repo(user_id, repo_key, owner, name):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO user_repos"
            " (user_id, repo_key, owner, name, is_admin, is_join) VALUES (?,?,?,?,0,1)",
            (user_id, repo_key, owner, name))
        db.commit()


@pytest.fixture(autouse=True)
def _seed_rows():
    _wipe()
    _seed_org(ORG)
    _seed_org(OTHER_ORG)
    _seed_managed(MEMBER_EMPTY_REPO, "org6981", "member-empty", ORG)
    _seed_managed(MEMBER_SECOND_REPO, "org6981", "member-second", ORG)
    _seed_managed(FOREIGN_REPO, "org6981other", "foreign", OTHER_ORG)
    _seed_managed(COLLAB_REPO, "org6981", "collab", ORG)
    _seed_member(ORG, MEMBER_UID)
    _seed_user_repo(COLLAB_UID, COLLAB_REPO, "org6981", "collab")
    yield
    _wipe()


def _denied(fn, *args, **kwargs):
    with pytest.raises(HTTPException) as exc:
        fn(*args, **kwargs)
    return exc.value


def test_org_member_bundle_carries_repo_read_capability(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    from src.domains.authz import db as authz_db, membership_sync, service

    authz_db.reset()
    authz_db.init()
    service.seed_min()
    try:
        assert "repo.code.read" in service.bundle_caps(service.get_bundle("org-member"))
        membership_sync.sync_member(ORG, MEMBER_UID, "member")
        read = service.decide({"subject": f"grape:{MEMBER_UID}", "capability": "repo.code.read",
                               "scope": f"org:{ORG}/repo:member-empty"})
        assert read["allow"] is True
        write = service.decide({"subject": f"grape:{MEMBER_UID}",
                                "capability": "repo.settings.write",
                                "scope": f"org:{ORG}/repo:member-empty"})
        assert write["allow"] is False
    finally:
        authz_db.reset()


def test_member_reads_and_lists_org_repos_without_user_repos(monkeypatch):
    from src.api.deps import check_repo_access
    from src.domains.mgmt.repo_visibility import visible_repo_keys
    from src.domains.mgmt.routes.repos import _filter_repos

    user = {"id": MEMBER_UID, "auth_type": "jwt"}
    check_repo_access(user, MEMBER_EMPTY_REPO)
    check_repo_access(user, MEMBER_SECOND_REPO)

    listed = {r["repo_key"] for r in _filter_repos(MEMBER_UID, [], org_id=ORG)}
    assert listed == {MEMBER_EMPTY_REPO, MEMBER_SECOND_REPO, COLLAB_REPO}
    assert listed == set(visible_repo_keys(MEMBER_UID, ORG))
    for row in _filter_repos(MEMBER_UID, [], org_id=ORG):
        assert row["role"] == "Member"
        assert row["can_host"] is False


def test_non_member_denied_and_absent_from_list():
    from src.api.deps import check_repo_access
    from src.domains.mgmt.routes.repos import _filter_repos

    outsider = {"id": OUTSIDER_UID, "auth_type": "jwt"}
    resp = _denied(check_repo_access, outsider, MEMBER_EMPTY_REPO)
    assert resp.status_code == 403
    assert _filter_repos(OUTSIDER_UID, [], org_id=ORG) == []

    _seed_member(OTHER_ORG, "6981x")
    other_listed = {r["repo_key"] for r in _filter_repos("6981x", [], org_id=OTHER_ORG)}
    assert other_listed == {FOREIGN_REPO}
    assert _denied(check_repo_access, {"id": "6981x", "auth_type": "jwt"},
                   MEMBER_EMPTY_REPO).status_code == 403


def test_external_collaborator_keeps_user_repos_path():
    from src.api.deps import check_repo_access, check_repo_write_access
    from src.domains.mgmt.routes.repos import _filter_repos

    user = {"id": COLLAB_UID, "auth_type": "jwt"}
    check_repo_access(user, COLLAB_REPO)
    check_repo_write_access(user, COLLAB_REPO, "repo.settings.write")
    from src.domains.mgmt.user.db import get_user_repos

    listed = {r["repo_key"] for r in _filter_repos(COLLAB_UID, get_user_repos(COLLAB_UID),
                                                   org_id=ORG)}
    assert listed == {COLLAB_REPO}


def test_read_only_member_write_is_denied_with_capability_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "enforce")
    from src.api.deps import check_repo_write_access
    from src.domains.authz import db as authz_db, membership_sync, service

    authz_db.reset()
    authz_db.init()
    service.seed_min()
    try:
        membership_sync.sync_member(ORG, MEMBER_UID, "member")
        user = {"id": MEMBER_UID, "auth_type": "jwt"}
        resp = _denied(check_repo_write_access, user, MEMBER_EMPTY_REPO, "repo.settings.write")
        assert resp.status_code == 403
        assert resp.detail["error_code"] == "PERMISSION_DENIED"
        assert resp.detail["capability"] == "repo.settings.write"
        assert resp.detail["scope"] == f"org:{ORG}/repo:member-empty"
    finally:
        authz_db.reset()


def test_member_with_repo_admin_binding_can_write(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "enforce")
    from src.api.deps import check_repo_write_access
    from src.domains.authz import db as authz_db, membership_sync, service

    authz_db.reset()
    authz_db.init()
    service.seed_min()
    try:
        membership_sync.sync_member(ORG, MEMBER_UID, "member")
        service.grant(f"grape:{MEMBER_UID}", "repo-admin", f"org:{ORG}/repo:member-empty",
                      granted_by="system")
        check_repo_write_access({"id": MEMBER_UID, "auth_type": "jwt"},
                                MEMBER_EMPTY_REPO, "repo.settings.write")
    finally:
        authz_db.reset()


def test_issue_list_rejects_cross_org_repo_in_off_mode(monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "off")
    from src.domains.runtime.routes.issues import list_repo_issues

    user = {"id": MEMBER_UID, "org_id": ORG, "auth_type": "jwt"}
    resp = _denied(
        list_repo_issues, "org6981other", "foreign", status="", sort_order="desc",
        mode="time", assignees="", creators="", q="", statuses="", page=1,
        per_page=50, recent_terminal=None, include_deleted=0, user=user,
    )
    assert resp.status_code == 403


def test_pdp_unavailable_fails_closed_with_503(monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_MODE", "enforce")
    from src.api import authz_pep
    from src.api.deps import check_repo_write_access

    def _boom(**kwargs):
        raise authz_pep.AuthzUnavailable("pdp down")

    monkeypatch.setattr(authz_pep, "check", _boom)
    user = {"id": MEMBER_UID, "auth_type": "jwt"}
    resp = _denied(check_repo_write_access, user, MEMBER_EMPTY_REPO, "repo.settings.write")
    assert resp.status_code == 503
    assert resp.detail["error_code"] == "AUTHZ_UNAVAILABLE"
