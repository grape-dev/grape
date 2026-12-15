"""REQ-07：重复 seed/升级不覆盖既有自定义角色与绑定。"""

import pytest


@pytest.fixture()
def authz_db(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    from src.domains.authz import db, service

    db.reset()
    db.init()
    service.seed_min()
    yield service
    db.reset()


def test_reseed_keeps_custom_role_and_binding(authz_db):
    from src.domains.authz import facade

    authz_db.create_bundle("测试角色", org_id="acme",
                           selector={"capabilities": ["org.member.read"]})
    authz_db.upsert_subject("grape:9", "human")
    facade.grant(subject="grape:9", bundle="测试角色", scope="org:acme", org_id="acme")
    before = facade.get_effective(subject="grape:9", capability="org.member.read", scope="org:acme")

    authz_db.seed_min()
    authz_db.seed_min()

    assert any(r["code"] == "测试角色" for r in facade.list_roles("acme"))
    after = facade.get_effective(subject="grape:9", capability="org.member.read", scope="org:acme")
    assert after["allow"] is True
    assert before["allow"] is True


def test_seed_keeps_system_bundles_present(authz_db):
    from src.domains.authz import facade

    authz_db.seed_min()
    codes = {r["code"] for r in facade.list_roles("")}
    assert {"org-owner", "org-admin", "org-member", "repo-admin", "repo-viewer"} <= codes