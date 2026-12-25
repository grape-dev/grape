"""VCS 角色快照 → 仓库级 authz 绑定分层同步。"""

import pytest


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    from src.domains.authz import db, service, vcs_role_sync

    db.reset()
    db.init()
    service.seed_min()
    monkeypatch.setattr(vcs_role_sync, "repo_scope_for",
                        lambda repo_key: "org:acme/repo:R")
    yield service, vcs_role_sync
    db.reset()


def _sync_codes(service, ref="grape:u1", scope="org:acme/repo:R"):
    from src.domains.authz import db
    rows = db.conn().execute(
        "SELECT u.code, b.granted_by FROM grape_t_auth_binding b"
        " JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
        " JOIN grape_t_auth_subject s ON s.id=b.subject_id"
        " WHERE s.external_ref=? AND b.scope_ref=? AND b.status='active'",
        (ref, scope),
    ).fetchall()
    return sorted({r[0] for r in rows if str(r[1] or "") == "vcs-role-sync"})


def test_role_mapping_boundaries(env):
    _, sync = env
    assert sync.project_snapshot({"state": "ok", "vcs_role": "admin"}) == ("ok", "repo-admin")
    assert sync.project_snapshot({"state": "ok", "vcs_role": "maintainer"}) == ("ok", "repo-maintainer")
    assert sync.project_snapshot({"state": "ok", "vcs_role": "developer"}) == ("ok", "repo-developer")
    assert sync.project_snapshot({"state": "ok", "vcs_role": "read"}) == ("ok", "repo-viewer")
    assert sync.project_snapshot({"state": "ok", "access_level": 30}) == ("ok", "repo-developer")
    assert sync.project_snapshot({"state": "denied"}) == ("denied", None)
    assert sync.project_snapshot({"state": "unknown"}) == ("unknown", None)


def test_snapshot_switch_replaces_sync_binding(env):
    svc, sync = env
    svc.upsert_subject("grape:u1", "human")
    svc.grant("grape:u1", "org-member", "org:acme", granted_by="system")

    res = sync.apply_snapshot("u1", "gitcode:acme/R", {"state": "ok", "vcs_role": "maintainer"})
    assert res["action"] == "synced" and res["granted"] is True
    assert _sync_codes(svc) == ["repo-maintainer"]
    assert svc.decide({"subject": "grape:u1", "capability": "repo.pull_request.merge",
                       "scope": "org:acme/repo:R",
                       "credential": {"kind": "jwt", "tier": "write"}})["allow"] is True

    res2 = sync.apply_snapshot("u1", "gitcode:acme/R", {"state": "ok", "vcs_role": "developer"})
    assert res2["action"] == "synced"
    assert _sync_codes(svc) == ["repo-developer"]
    assert svc.decide({"subject": "grape:u1", "capability": "repo.pull_request.merge",
                       "scope": "org:acme/repo:R",
                       "credential": {"kind": "jwt", "tier": "write"}})["allow"] is False


def test_unknown_keeps_confirmed_binding(env):
    svc, sync = env
    svc.upsert_subject("grape:u1", "human")
    svc.grant("grape:u1", "org-member", "org:acme", granted_by="system")
    sync.apply_snapshot("u1", "gitcode:acme/R", {"state": "ok", "vcs_role": "admin"})
    res = sync.apply_snapshot("u1", "gitcode:acme/R", {"state": "unknown"})
    assert res["action"] == "preserve_unknown"
    assert _sync_codes(svc) == ["repo-admin"]
    # 上游确认 denied 才收写；组织成员读基线仍在
    res2 = sync.apply_snapshot("u1", "gitcode:acme/R", {"state": "denied"})
    assert res2["action"] == "revoked_denied"
    assert _sync_codes(svc) == []
    assert svc.decide({"subject": "grape:u1", "capability": "repo.code.read",
                       "scope": "org:acme/repo:R",
                       "credential": {"kind": "jwt", "tier": "read"}})["allow"] is True


def test_manual_binding_overrides_vcs_sync(env):
    svc, sync = env
    svc.upsert_subject("grape:u1", "human")
    svc.grant("grape:u1", "repo-admin", "org:acme/repo:R", granted_by="u-admin")
    sync.apply_snapshot("u1", "gitcode:acme/R", {"state": "ok", "vcs_role": "developer"})
    active = {b["bundle_code"]: b for b in svc.list_bindings("org:acme/repo:R", "grape:u1")
              if b.get("status") == "active"}
    from src.domains.authz import db
    row = db.conn().execute(
        "SELECT granted_by FROM grape_t_auth_binding b"
        " JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
        " JOIN grape_t_auth_subject s ON s.id=b.subject_id"
        " WHERE s.external_ref='grape:u1' AND b.scope_ref='org:acme/repo:R'"
        " AND b.status='active' AND u.code='repo-admin'"
    ).fetchone()
    assert set(active) == {"repo-admin"}
    assert row and row[0] == "u-admin"
    assert _sync_codes(svc) == []


def test_legacy_link_org_binding_is_not_removed(env):
    svc, sync = env
    svc.upsert_subject("grape:u1", "human")
    svc.grant("grape:u1", "repo-admin", "org:acme/repo:R", granted_by="link-org")
    res = sync.apply_snapshot("u1", "gitcode:acme/R", {"state": "ok", "vcs_role": "developer"})
    assert res["action"] == "preserve_legacy"
    active = {b["bundle_code"] for b in svc.list_bindings("org:acme/repo:R", "grape:u1")
              if b.get("status") == "active"}
    assert active == {"repo-admin"}


def test_unresolved_scope_fails_closed(env, monkeypatch):
    svc, sync = env
    monkeypatch.setattr(sync, "repo_scope_for", lambda repo_key: "")
    res = sync.apply_snapshot("u1", "gitcode:acme/R", {"state": "ok", "vcs_role": "admin"})
    assert res["action"] == "skip_scope_unresolved"
    assert _sync_codes(svc) == []


def test_sync_revoke_records_system_operator(env, monkeypatch):
    svc, sync = env
    from src.domains.mgmt.audit import bridge

    class _Writer:
        def __init__(self):
            self.events = []

        def write(self, event):
            self.events.append(event)

    writer = _Writer()
    monkeypatch.setenv("GRAPE_AUDIT_ENABLED", "1")
    monkeypatch.setattr(bridge, "_STORE", writer)
    svc.upsert_subject("grape:u1", "human")
    svc.grant("grape:u1", "org-member", "org:acme", granted_by="system")
    sync.apply_snapshot("u1", "gitcode:acme/R", {"state": "ok", "vcs_role": "maintainer"})
    writer.events.clear()

    res = sync.apply_snapshot("u1", "gitcode:acme/R", {"state": "denied"})
    assert res["action"] == "revoked_denied"

    revokes = [e for e in writer.events if e.event_type == "authz_revoke"]
    assert len(revokes) == 1
    event = revokes[0]
    assert event.actor.id == "system"
    assert event.actor.type == "system"
    assert event.detail["operator_id"] == "system"
    assert event.detail["operator_type"] == "system"
    assert event.detail["operator_source"] == "system:vcs_role_sync"