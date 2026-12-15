"""ORG-01：邀请只允许主组织角色，自定义角色作为附加 org binding。"""

import pytest
from fastapi import HTTPException


@pytest.fixture()
def authz_db(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    from src.domains.authz import db, service

    db.reset()
    db.init()
    service.seed_min()
    yield service
    db.reset()


def test_owner_cannot_be_invited():
    from src.domains.mgmt.routes.orgs import _validate_main_member_role

    with pytest.raises(HTTPException) as exc:
        _validate_main_member_role("owner")
    assert exc.value.status_code == 400
    assert exc.value.detail["error_code"] == "OWNER_TRANSFER_REQUIRED"


def test_main_role_is_member_or_admin():
    from src.domains.mgmt.routes.orgs import _validate_main_member_role

    assert _validate_main_member_role("member") == "member"
    assert _validate_main_member_role("admin") == "admin"
    with pytest.raises(HTTPException):
        _validate_main_member_role("superuser")


def test_additional_role_must_be_custom_org_role(authz_db):
    from src.domains.mgmt.routes.orgs import _grant_additional_roles

    with pytest.raises(HTTPException) as exc:
        _grant_additional_roles("acme", "9", ["missing-role"], "tester")
    assert exc.value.detail["error_code"] == "ROLE_NOT_FOUND"


def test_additional_role_is_granted_on_org_scope(authz_db):
    from src.domains.authz import facade
    from src.domains.mgmt.routes.orgs import _grant_additional_roles

    authz_db.create_bundle("reviewer", org_id="acme",
                           selector={"capabilities": ["org.member.read"]})
    granted = _grant_additional_roles("acme", "9", ["reviewer"], "tester")

    assert granted == ["reviewer"]
    rows = facade.list_bindings(scope_ref="org:acme", subject_ref="grape:9")
    assert any(r.get("bundle_code") == "reviewer" for r in rows)