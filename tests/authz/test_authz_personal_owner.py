"""personal-owner 系统角色、保护语义与个人空间 owner 同步。"""

import pytest


@pytest.fixture()
def authz(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    from src.domains.authz import db, service

    db.reset()
    db.init()
    service.seed_min()
    yield service
    db.reset()


def _active_codes(service, scope, ref):
    return [b["bundle_code"] for b in service.list_bindings(scope, ref)
            if b.get("status") == "active"]


def test_personal_owner_role_seeded_with_read_baseline(authz):
    role = authz.get_bundle("personal-owner")
    assert role and role.get("is_system")
    caps = authz.bundle_caps(role)
    assert "org.member.create" in caps
    assert "repo.code.read" in caps
    assert "repo.code.push" not in caps
    assert "repo.settings.write" not in caps
    roles = {r["code"]: r for r in authz.list_bundles("")}
    assert roles["personal-owner"]["name_zh"] == "个人空间所有者"


def test_personal_owner_self_escalation_denied(authz):
    authz.upsert_subject("grape:u1", "human")
    with pytest.raises(ValueError, match="SELF_ESCALATION_DENIED"):
        authz.grant("grape:u1", "personal-owner", "org:p1", granted_by="u1")


def test_personal_owner_human_revoke_is_protected(authz):
    authz.upsert_subject("grape:u1", "human")
    authz.grant("grape:u1", "personal-owner", "org:p1", granted_by="system")
    with pytest.raises(ValueError, match="PERSONAL_OWNER_PROTECTED"):
        authz.revoke("grape:u1", "personal-owner", "org:p1")
    assert _active_codes(authz, "org:p1", "grape:u1") == ["personal-owner"]


def test_personal_owner_human_revoke_protected_even_with_api_key_owners(authz):
    authz.upsert_subject("grape:u1", "human")
    authz.grant("grape:u1", "personal-owner", "org:p1", granted_by="system")
    for i in range(3):
        ref = f"key:k{i}"
        authz.upsert_subject(ref, "service")
        authz.grant(ref, "personal-owner", "org:p1", granted_by="legacy-api-key-backfill")
    with pytest.raises(ValueError, match="PERSONAL_OWNER_PROTECTED"):
        authz.revoke("grape:u1", "personal-owner", "org:p1")
    assert _active_codes(authz, "org:p1", "grape:u1") == ["personal-owner"]
    assert authz.revoke("key:k0", "personal-owner", "org:p1")["revoked"] == 1


def test_last_owner_protection_only_counts_human_owners(authz):
    authz.upsert_subject("grape:u1", "human")
    authz.grant("grape:u1", "org-owner", "org:t1", granted_by="system")
    authz.upsert_subject("key:k1", "service")
    authz.grant("key:k1", "org-owner", "org:t1", granted_by="legacy-api-key-backfill")
    with pytest.raises(ValueError, match="LAST_OWNER_PROTECTED"):
        authz.revoke("grape:u1", "org-owner", "org:t1")
    assert authz.revoke("key:k1", "org-owner", "org:t1")["revoked"] == 1


def test_last_owner_protection_blocks_service_owner_without_human_owner(authz):
    authz.upsert_subject("key:k1", "service")
    authz.grant("key:k1", "org-owner", "org:t1", granted_by="system")
    with pytest.raises(ValueError, match="LAST_OWNER_PROTECTED"):
        authz.revoke("key:k1", "org-owner", "org:t1")


def test_personal_owner_api_grant_is_blocked(authz):
    from src.api.authz_config import BindingOp, bindings_op

    authz.upsert_subject("grape:u1", "human")
    authz.grant("grape:u1", "org-owner", "org:p1", granted_by="system")
    # 直接验证配置面拒绝语义（守卫用同一 authz 绑定）
    with pytest.raises(Exception) as ei:
        bindings_op(
            BindingOp(op="grant", subject="grape:u1", bundle="personal-owner",
                      scope="org:p1", org_id="p1"),
            user={"id": "u1", "auth_type": "jwt"},
        )
    assert "OWNER_TRANSFER_REQUIRED" in str(ei.value)


def test_membership_sync_personal_org_uses_personal_owner(authz, monkeypatch):
    from src.domains.authz import membership_sync
    from src.domains.mgmt.user import org_db

    monkeypatch.setattr(org_db, "is_org_personal", lambda org_id: str(org_id) == "p1")
    # 历史 org-owner 绑定在同步时被替换
    authz.upsert_subject("grape:u1", "human")
    authz.grant("grape:u1", "org-owner", "org:p1", granted_by="system")
    membership_sync.sync_owner("p1", "u1")
    codes = _active_codes(authz, "org:p1", "grape:u1")
    assert codes == ["personal-owner"]

    # 团队组织仍用 org-owner
    membership_sync.sync_owner("t1", "u2")
    assert _active_codes(authz, "org:t1", "grape:u2") == ["org-owner"]

def test_membership_sync_does_not_downgrade_personal_owner(authz, monkeypatch):
    from src.domains.authz import membership_sync
    from src.domains.mgmt.user import org_db

    monkeypatch.setattr(org_db, "is_org_personal", lambda org_id: str(org_id) == "p1")
    membership_sync.sync_owner("p1", "u1")
    for role in ("admin", "member"):
        res = membership_sync.sync_member("p1", "u1", role)
        assert res is None
        assert _active_codes(authz, "org:p1", "grape:u1") == ["personal-owner"]


def test_facade_owner_lookup_and_personal_owner_migration(authz, monkeypatch, tmp_path):
    import contextlib
    import sqlite3
    from src.domains.authz import facade, membership_sync
    from src.domains.mgmt.user import org_db

    monkeypatch.setattr(org_db, "is_org_personal", lambda org_id: str(org_id) == "p1")
    assert facade.owner_bundle_for_org("p1") == "personal-owner"
    assert facade.owner_bundle_for_org("t1") == "org-owner"

    conn = sqlite3.connect(str(tmp_path / "mgmt.sqlite"))
    conn.execute("CREATE TABLE organization (id TEXT, owner_id TEXT, is_personal INT)")
    conn.executemany("INSERT INTO organization VALUES (?,?,?)",
                     [("p1", "u1", 1), ("p2", "u2", 1), ("t1", "u3", 0)])
    conn.commit()
    monkeypatch.setattr(org_db, "db", conn)
    monkeypatch.setattr(org_db, "db_lock", contextlib.nullcontext())
    calls = []
    monkeypatch.setattr(membership_sync, "sync_owner", lambda o, u: calls.append((o, u)))

    dry = membership_sync.migrate_personal_owners(dry_run=True)
    assert dry["candidates"] == 2 and dry["switched"] == 0 and calls == []
    res = membership_sync.migrate_personal_owners(dry_run=False)
    assert res["switched"] == 2 and sorted(calls) == [("p1", "u1"), ("p2", "u2")]
