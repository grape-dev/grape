
from __future__ import annotations

import json
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

USER_ID = 9
ORG_NAME = "UI 契约测试组织"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    from src.domains.authz import db, service

    db.reset()
    db.init()
    service.seed_min()
    from src.api import authz_config
    from src.api.deps import get_current_user_or_api_key

    app = FastAPI()
    app.include_router(authz_config.router)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": USER_ID, "auth_type": "jwt", "username": "tester",
    }
    with TestClient(app) as c:
        yield c
    db.reset()


@pytest.fixture()
def org_id():
    org = f"orgui-{uuid.uuid4().hex[:10]}"
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        db.execute(
            "INSERT INTO organization (id, name, slug, owner_id, is_personal)"
            " VALUES (?,?,?,?,0)",
            (org, ORG_NAME, org, "1"),
        )
        db.commit()
    yield org
    with db_lock:
        db.execute("DELETE FROM organization WHERE id=?", (org,))
        db.commit()


def _insert_legacy_active_binding(subject_ref: str, bundle: str, scope_ref: str, org_id: str) -> None:
    from src.domains.authz import db, service

    subject = service.get_subject(subject_ref)
    subject_bundle = service.get_bundle(bundle, org_id) or service.get_bundle(bundle, "")
    caps = sorted(service.bundle_caps(subject_bundle))
    c = db.conn()
    c.execute(
        "INSERT INTO grape_t_auth_binding(id,subject_id,bundle_id,scope_ref,exclusions,"
        " template_version,caps_snapshot,granted_by,status,valid_from,valid_until,layer)"
        " VALUES(?,?,?,?,?,?,?,?,'active',?,NULL,?)",
        (str(uuid.uuid4()), subject["id"], subject_bundle["id"], scope_ref, "[]",
         int(subject_bundle["version"]), json.dumps(caps), "legacy", service.now(),
         "resource" if "/repo:" in scope_ref else "org"),
    )
    c.commit()


def test_roles_labels_custom_org_and_repo_roles(client, org_id):
    from src.api import authz_local
    from src.domains.authz import service

    authz_local.upsert_subject(f"grape:{USER_ID}")
    authz_local.grant(subject=f"grape:{USER_ID}", bundle="org-member", scope=f"org:{org_id}")
    service.create_bundle("org-auditor", org_id, caps=["org.audit.read"])
    service.create_bundle("repo-triager", org_id, caps=["repo.issue.read", "repo.issue.create"])

    res = client.get("/api/authz/roles", params={"org_id": org_id})
    assert res.status_code == 200
    by_code = {x["code"]: x for x in res.json()["items"]}

    assert by_code["org-auditor"]["role_domain"] == "org"
    assert by_code["repo-triager"]["role_domain"] == "repo"
    assert by_code["org-admin"]["role_domain"] == "org"
    assert by_code["repo-admin"]["role_domain"] == "repo"

    assert {c["domain"] for c in authz_local.role_capabilities("org-auditor", org_id)["items"]} == {"org"}
    assert {c["domain"] for c in authz_local.role_capabilities("repo-triager", org_id)["items"]} == {"repo"}


def test_my_bindings_collapses_duplicate_active_and_hides_revoked(client, org_id):
    from src.api import authz_local

    kept_scope = f"org:{org_id}/repo:A"
    revoked_scope = f"org:{org_id}/repo:B"
    authz_local.upsert_subject(f"grape:{USER_ID}")
    authz_local.grant(subject=f"grape:{USER_ID}", bundle="repo-admin", scope=kept_scope)
    _insert_legacy_active_binding(f"grape:{USER_ID}", "repo-admin", kept_scope, org_id)
    authz_local.grant(subject=f"grape:{USER_ID}", bundle="repo-viewer", scope=revoked_scope)
    authz_local.revoke(subject=f"grape:{USER_ID}", bundle="repo-viewer", scope=revoked_scope)

    raw = authz_local.list_bindings(subject_ref=f"grape:{USER_ID}")
    duplicates = [b for b in raw if b["scope_ref"] == kept_scope and b["bundle_code"] == "repo-admin"]
    assert len(duplicates) == 2
    assert all(b["status"] == "active" for b in duplicates)
    assert any(b["scope_ref"] == revoked_scope and b["status"] == "revoked" for b in raw)

    res = client.get("/api/authz/my-bindings")
    assert res.status_code == 200
    items = res.json()["items"]

    kept = [b for b in items if b["scope_ref"] == kept_scope and b["bundle_code"] == "repo-admin"]
    assert len(kept) == 1
    item = kept[0]
    assert item["bundle_name"] == "仓库管理员（全部）"
    assert item["scope_org"] == ORG_NAME
    assert item["scope_repo"] == "A"
    assert all(b["scope_ref"] != revoked_scope for b in items)
    assert {"bundle_name", "scope_org", "scope_repo"} <= set(item)


def test_bindings_scope_prefix_covers_org_and_repos_only(client, org_id):
    from src.api import authz_local

    other_org = "orgui-elsewhere"
    org_scope = f"org:{org_id}"
    repo_scope = f"{org_scope}/repo:A"
    foreign_scope = f"org:{other_org}/repo:B"
    authz_local.upsert_subject(f"grape:{USER_ID}")
    authz_local.grant(subject=f"grape:{USER_ID}", bundle="org-admin", scope=org_scope)
    authz_local.grant(subject=f"grape:{USER_ID}", bundle="repo-admin", scope=repo_scope)
    authz_local.grant(subject=f"grape:{USER_ID}", bundle="repo-admin", scope=foreign_scope)
    authz_local.grant(subject=f"grape:{USER_ID}", bundle="platform-auditor", scope="platform")

    all_scopes = {b["scope_ref"] for b in authz_local.list_bindings(subject_ref=f"grape:{USER_ID}")}
    assert {foreign_scope, "platform"} <= all_scopes

    res = client.get("/api/authz/bindings", params={
        "scope_prefix": org_scope, "subject_ref": f"grape:{USER_ID}",
    })
    assert res.status_code == 200
    assert {b["scope_ref"] for b in res.json()["items"]} == {org_scope, repo_scope}
