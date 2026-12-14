"""组织/成员变更钩子：authz 即时同步（best-effort）。"""

import pytest


def test_membership_sync_owner_and_roles(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    monkeypatch.setenv("GRAPE_AUTHZ_LOCAL", "1")
    from src.domains.authz import db, membership_sync, service

    db.reset()
    db.init()
    service.seed_min()
    try:
        membership_sync.sync_owner("org-1", "u-1")
        sub = service.get_subject("grape:u-1")
        assert sub
        codes = [b["bundle_code"] for b in service.list_bindings("org:org-1", "grape:u-1") if b.get("status") == "active"]
        assert "org-owner" in codes

        membership_sync.sync_member("org-1", "u-2", "member")
        codes2 = [b["bundle_code"] for b in service.list_bindings("org:org-1", "grape:u-2") if b.get("status") == "active"]
        assert codes2 == ["org-member"]

        membership_sync.sync_member("org-1", "u-2", "admin")
        codes3 = [b["bundle_code"] for b in service.list_bindings("org:org-1", "grape:u-2") if b.get("status") == "active"]
        assert codes3 == ["org-admin"]

        membership_sync.remove_member("org-1", "u-2")
        codes4 = [b["bundle_code"] for b in service.list_bindings("org:org-1", "grape:u-2") if b.get("status") == "active"]
        assert codes4 == []

        service.grant("grape:u-1", "repo-admin", "org:org-1/repo:R", granted_by="system")
        assert service.list_bindings("org:org-1/repo:R", "grape:u-1")
        membership_sync.purge_org("org-1")
        assert not [b for b in service.list_bindings("org:org-1", "grape:u-1")
                    if b.get("status") == "active"]
        assert not [b for b in service.list_bindings("org:org-1/repo:R", "grape:u-1")
                    if b.get("status") == "active"]
    finally:
        db.reset()