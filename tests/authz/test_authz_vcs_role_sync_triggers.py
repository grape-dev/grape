"""VCS 角色同步触发面、周期对账与 enforce 门禁。"""

from __future__ import annotations

import json
import time

import pytest
from fastapi import HTTPException


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    from src.domains.authz import db, service, vcs_role_sync

    db.reset()
    db.init()
    service.seed_min()
    monkeypatch.setattr(vcs_role_sync, "repo_scope_for",
                        lambda repo_key: "org:acme/repo:R")
    yield service, vcs_role_sync, monkeypatch
    with vcs_role_sync._PENDING_LOCK:
        for timer in vcs_role_sync._PENDING.values():
            timer.cancel()
        vcs_role_sync._PENDING.clear()
    db.reset()


def _sync_codes(service, uid, scope="org:acme/repo:R"):
    from src.domains.authz import db
    rows = db.conn().execute(
        "SELECT u.code, b.granted_by FROM grape_t_auth_binding b"
        " JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
        " JOIN grape_t_auth_subject s ON s.id=b.subject_id"
        " WHERE s.external_ref=? AND b.scope_ref=? AND b.status='active'",
        (f"grape:{uid}", scope),
    ).fetchall()
    return {str(r[0]): str(r[1] or "") for r in rows}


def test_role_mapping_covers_all_six_boundaries(env):
    _, sync, _ = env
    assert sync.project_snapshot({"state": "ok", "vcs_role": "admin"}) == ("ok", "repo-admin")
    assert sync.project_snapshot({"state": "ok", "vcs_role": "owner"}) == ("ok", "repo-admin")
    assert sync.project_snapshot({"state": "ok", "vcs_role": "maintainer"}) == ("ok", "repo-maintainer")
    assert sync.project_snapshot({"state": "ok", "vcs_role": "developer"}) == ("ok", "repo-developer")
    assert sync.project_snapshot({"state": "ok", "vcs_role": "read"}) == ("ok", "repo-viewer")
    assert sync.project_snapshot({"state": "ok", "vcs_role": "none"}) == ("denied", None)
    assert sync.project_snapshot({"state": "denied"}) == ("denied", None)
    assert sync.project_snapshot({"state": "unknown"}) == ("unknown", None)


def test_enqueue_sync_dispatches_async_without_inline_call(env):
    _, sync, monkeypatch = env
    jobs = []
    calls = []
    monkeypatch.setattr(sync, "_spawn_async", lambda fn, name: jobs.append(fn))
    monkeypatch.setattr(sync, "sync_user_repo",
                        lambda uid, rk, *, trigger="": calls.append((uid, rk, trigger)) or {"state": "ok"})
    assert sync.enqueue_sync("u1", "gitcode:acme/R", trigger="webhook-member:add") is True
    assert calls == []
    jobs[0]()
    assert calls == [("u1", "gitcode:acme/R", "webhook-member:add")]


def test_enqueue_repo_users_fans_out_related_users(env):
    _, sync, monkeypatch = env
    monkeypatch.setattr(sync, "list_repo_related_users", lambda rk: ["u1", "u2"])
    jobs, calls = [], []
    monkeypatch.setattr(sync, "_spawn_async", lambda fn, name: jobs.append(fn))
    monkeypatch.setattr(sync, "sync_user_repo",
                        lambda uid, rk, *, trigger="": calls.append((uid, rk, trigger)) or {"state": "ok"})
    assert sync.enqueue_repo_users("gitcode:acme/R", trigger="org-bind", extra_users=["u3"]) == 3
    assert calls == []
    jobs[0]()
    assert sorted(calls) == [
        ("u1", "gitcode:acme/R", "org-bind"),
        ("u2", "gitcode:acme/R", "org-bind"),
        ("u3", "gitcode:acme/R", "org-bind"),
    ]


def test_login_backfill_is_debounced_per_user(env):
    _, sync, monkeypatch = env
    monkeypatch.setenv("GRAPE_AUTHZ_SYNC_DEBOUNCE_SECONDS", "0")
    monkeypatch.setattr(sync, "list_user_sync_candidates",
                        lambda uid: ["gitcode:acme/R", "github:acme/X"])
    jobs, calls = [], []
    monkeypatch.setattr(sync, "_spawn_async", lambda fn, name: jobs.append(fn))
    monkeypatch.setattr(sync, "sync_user_repo",
                        lambda uid, rk, *, trigger="": calls.append((uid, rk, trigger)) or {"state": "ok"})
    assert sync.enqueue_user_candidates("u1", trigger="login") is True
    jobs[0]()
    assert sorted(calls) == [
        ("u1", "gitcode:acme/R", "login"),
        ("u1", "github:acme/X", "login"),
    ]

    monkeypatch.setenv("GRAPE_AUTHZ_SYNC_DEBOUNCE_SECONDS", "60")
    monkeypatch.setattr(sync, "_spawn_async", lambda fn, name: jobs.append(fn))
    assert sync.enqueue_user_candidates("u9", trigger="login") is True
    assert sync.enqueue_user_candidates("u9", trigger="login") is False


def test_member_event_parses_and_enqueues_affected_user(env):
    _, sync, monkeypatch = env
    calls = []
    monkeypatch.setattr(sync, "enqueue_sync",
                        lambda uid, rk, *, trigger="": calls.append((uid, rk, trigger)) or True)
    monkeypatch.setattr(
        "src.domains.mgmt.public.resolve_user_id_by_platform_login",
        lambda provider, login: "uid-1" if (provider, login) == ("github", "alice") else 0,
    )
    payload = {"action": "added", "member": {"login": "alice"},
               "repository": {"full_name": "acme/R"}}
    res = sync.handle_member_event("github", "github:acme/R", "membership", payload)
    assert res == {"handled": True, "enqueued": True, "action": "added", "uid": "uid-1"}
    assert calls == [("uid-1", "github:acme/R", "webhook-member:added")]
    assert sync.parse_member_event("github", "github:acme/R", "issues", payload) is None
    removed = sync.handle_member_event(
        "gitcode", "gitcode:acme/R", "member", {"action": "remove", "user": {"username": "bob"}})
    assert removed["handled"] is True and removed["enqueued"] is False
    assert removed["reason"] == "USER_NOT_MAPPED"


def test_reconcile_dry_run_apply_idempotent_and_state_semantics(env):
    service, sync, monkeypatch = env
    users = ["u-ok", "u-denied", "u-unknown", "u-legacy", "u-manual", "u-nocred"]
    candidates = [{"uid": uid, "repo_key": "gitcode:acme/R",
                   "scope": "org:acme/repo:R"} for uid in users]
    monkeypatch.setattr(sync, "list_backfill_candidates", lambda: candidates)
    snapshots = {
        "u-ok": {"state": "ok", "vcs_role": "developer"},
        "u-denied": {"state": "denied"},
        "u-unknown": {"state": "unknown"},
        "u-legacy": {"state": "ok", "vcs_role": "developer"},
        "u-manual": {"state": "ok", "vcs_role": "developer"},
        "u-nocred": {"state": "unknown", "reason": "NO_USER_CREDENTIAL"},
    }
    service.upsert_subject("grape:u-denied", "human")
    service.grant("grape:u-denied", "repo-admin", "org:acme/repo:R", granted_by="vcs-role-sync")
    service.upsert_subject("grape:u-unknown", "human")
    service.grant("grape:u-unknown", "repo-admin", "org:acme/repo:R", granted_by="vcs-role-sync")
    service.upsert_subject("grape:u-legacy", "human")
    service.grant("grape:u-legacy", "repo-admin", "org:acme/repo:R", granted_by="link-org")
    service.upsert_subject("grape:u-manual", "human")
    service.grant("grape:u-manual", "repo-admin", "org:acme/repo:R", granted_by="u-admin")
    service.grant("grape:u-manual", "repo-viewer", "org:acme/repo:R", granted_by="vcs-role-sync")

    probe = lambda uid, rk: snapshots[uid]
    dry = sync.reconcile_vcs_roles(dry_run=True, probe=probe)
    assert dry["add"] == 1
    assert dry["remove"] == 2
    assert dry["unknown"] == 2
    assert dry["legacy"] == 1
    assert dry["manual_override"] == 1
    assert _sync_codes(service, "u-ok") == {}
    assert _sync_codes(service, "u-denied") == {"repo-admin": "vcs-role-sync"}

    first = sync.reconcile_vcs_roles(probe=probe)
    assert first["add"] == 1 and first["remove"] == 2
    assert _sync_codes(service, "u-ok") == {"repo-developer": "vcs-role-sync"}
    assert _sync_codes(service, "u-denied") == {}
    assert _sync_codes(service, "u-unknown") == {"repo-admin": "vcs-role-sync"}
    assert _sync_codes(service, "u-legacy") == {"repo-admin": "link-org"}
    assert _sync_codes(service, "u-manual") == {"repo-admin": "u-admin"}
    assert _sync_codes(service, "u-nocred") == {}
    assert sync._meta_get("vcs_role_sync_last_run_at")
    assert sync._meta_get("vcs_role_sync_last_result") == "ok"

    second = sync.reconcile_vcs_roles(probe=probe)
    assert second["add"] == 0 and second["remove"] == 0
    assert _sync_codes(service, "u-ok") == {"repo-developer": "vcs-role-sync"}


def test_sync_status_reports_coverage_and_enforce_gate(env):
    _, sync, monkeypatch = env
    candidates = [
        {"uid": "u1", "repo_key": "gitcode:acme/R", "scope": "org:acme/repo:R"},
        {"uid": "u2", "repo_key": "gitcode:acme/R", "scope": "org:acme/repo:R"},
    ]
    monkeypatch.setattr(sync, "list_backfill_candidates", lambda: candidates)
    blocked = sync.sync_status()
    assert blocked["coverage"] == 0.0
    assert blocked["pending"] == 2
    assert "coverage_below_threshold" in blocked["alerts"]
    assert "reconcile_never_run" in blocked["alerts"]
    assert sync.enforce_gate()["ok"] is False

    for uid in ("u1", "u2"):
        sync.apply_snapshot(uid, "gitcode:acme/R", {"state": "ok", "vcs_role": "developer"})
    sync._meta_set("vcs_role_sync_last_run_at",
                   time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    sync._meta_set("vcs_role_sync_last_result", "ok")
    ready = sync.sync_status()
    assert ready["coverage"] == 1.0 and ready["pending"] == 0 and ready["ok"] is True
    assert sync.enforce_gate()["ok"] is True


def test_manual_refresh_endpoint_audits_and_guards_other_user(env):
    _, sync, monkeypatch = env
    from src.domains.mgmt.routes import repos as repos_route

    audits = []
    monkeypatch.setattr(repos_route, "resolve_managed_repo_key",
                        lambda owner, repo: "gitcode:acme/R")
    monkeypatch.setattr(repos_route, "_require_repo_access", lambda *a, **k: None)
    monkeypatch.setattr(repos_route, "log_audit",
                        lambda event_type, **kw: audits.append((event_type, kw)))
    monkeypatch.setattr(sync, "refresh_user_role",
                        lambda uid, rk, *, trigger="manual": {
                            "state": "ok", "target": "repo-developer",
                            "action": "synced", "granted": True, "revoked": [],
                            "manual_override": False})
    monkeypatch.setattr(sync, "get_snapshot",
                        lambda uid, rk: {"state": "ok", "vcs_role": "developer"})
    user = {"id": "u1", "auth_type": "jwt"}

    res = repos_route.refresh_repo_vcs_role("acme", "R", None, "", user)
    assert res["vcs_role"] == "developer" and res["granted"] is True
    assert audits and audits[0][0] == "authz_vcs_role_refresh"
    assert audits[0][1]["user_id"] == "u1" and audits[0][1]["operator_id"] == "u1"
    assert audits[0][1]["detail"]["repo_key"] == "gitcode:acme/R"

    monkeypatch.setattr(repos_route, "_can_refresh_other_user", lambda u, rk: False)
    with pytest.raises(HTTPException) as exc:
        repos_route.refresh_repo_vcs_role(
            "acme", "R", repos_route.VcsRoleRefreshBody(user_id="u2"), "", user)
    assert exc.value.status_code == 403


def test_sync_status_excludes_terminal_states_from_coverage(env):
    service, sync, monkeypatch = env
    users = ("u-ok", "u-manual", "u-legacy", "u-denied")
    candidates = [{"uid": uid, "repo_key": "gitcode:acme/R",
                   "scope": "org:acme/repo:R"} for uid in users]
    monkeypatch.setattr(sync, "list_backfill_candidates", lambda: candidates)
    monkeypatch.setattr(sync, "_snapshot_state_map",
                        lambda: {("u-denied", "gitcode:acme/r"): "denied"})
    service.upsert_subject("grape:u-ok", "human")
    service.grant("grape:u-ok", "repo-developer", "org:acme/repo:R",
                  granted_by="vcs-role-sync")
    service.upsert_subject("grape:u-manual", "human")
    service.grant("grape:u-manual", "repo-admin", "org:acme/repo:R",
                  granted_by="u-admin")
    service.upsert_subject("grape:u-legacy", "human")
    service.grant("grape:u-legacy", "repo-admin", "org:acme/repo:R",
                  granted_by="link-org")
    sync._meta_set("vcs_role_sync_last_run_at",
                   time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    sync._meta_set("vcs_role_sync_last_result", "ok")
    status = sync.sync_status()
    assert status["synced"] == 1
    assert status["pending"] == 0
    assert status["manual_override"] == 1
    assert status["legacy"] == 1
    assert status["denied"] == 1
    assert status["coverage"] == 1.0
    assert status["ok"] is True


def test_reconcile_batch_cursor_rotates_candidates(env):
    _, sync, monkeypatch = env
    candidates = [
        {"uid": "u1", "repo_key": "gitcode:acme/R", "scope": "org:acme/repo:R"},
        {"uid": "u2", "repo_key": "gitcode:acme/R", "scope": "org:acme/repo:R"},
    ]
    monkeypatch.setattr(sync, "list_backfill_candidates", lambda: candidates)
    calls = []

    def probe(uid, rk):
        calls.append(uid)
        return {"state": "ok", "vcs_role": "developer"}

    first = sync.reconcile_vcs_roles(batch_size=1, probe=probe)
    second = sync.reconcile_vcs_roles(batch_size=1, probe=probe)
    assert calls == ["u1", "u2"]
    assert first["applied"] == 1 and second["applied"] == 1


def test_reconcile_counts_plan_and_apply_failures(env):
    service, sync, monkeypatch = env
    candidates = [{"uid": "u1", "repo_key": "gitcode:acme/R",
                   "scope": "org:acme/repo:R"}]
    monkeypatch.setattr(sync, "list_backfill_candidates", lambda: candidates)
    original_plan = sync._plan_change

    monkeypatch.setattr(sync, "_plan_change", lambda *a, **k: {
        "state": "ok", "target": "repo-developer", "action": "error",
        "add": [], "remove": [], "manual_override": False})
    plan_failed = sync.reconcile_vcs_roles(
        dry_run=True, probe=lambda uid, rk: {"state": "ok", "vcs_role": "developer"})
    assert plan_failed["failed"] == 1

    monkeypatch.setattr(sync, "_plan_change", original_plan)

    def boom(*a, **k):
        raise RuntimeError("grant failed")

    monkeypatch.setattr(service, "grant", boom)
    apply_failed = sync.reconcile_vcs_roles(
        probe=lambda uid, rk: {"state": "ok", "vcs_role": "developer"})
    assert apply_failed["failed"] == 1
    assert sync._meta_get("vcs_role_sync_last_result") == "failed"


def test_member_pending_recorded_for_unmapped_and_consumed_by_reconcile(env):
    service, sync, monkeypatch = env
    monkeypatch.setattr(
        "src.domains.mgmt.public.resolve_user_id_by_platform_login",
        lambda provider, login: 0,
    )
    res = sync.handle_member_event(
        "github", "github:acme/R", "membership",
        {"action": "added", "member": {"login": "alice"}})
    assert res["reason"] == "USER_NOT_MAPPED"
    pending = sync._list_member_pending()
    assert len(pending) == 1 and pending[0][1]["repo_key"] == "github:acme/R"

    monkeypatch.setattr(sync, "list_backfill_candidates", lambda: [])
    monkeypatch.setattr(
        "src.domains.mgmt.public.resolve_user_id_by_platform_login",
        lambda provider, login: "uid-7",
    )
    monkeypatch.setattr(sync, "probe_snapshot",
                        lambda uid, rk: {"state": "ok", "vcs_role": "developer"})
    sync.reconcile_vcs_roles()
    assert sync._list_member_pending() == []
    assert _sync_codes(service, "uid-7") == {"repo-developer": "vcs-role-sync"}


def test_login_backfill_consumes_matched_member_pending(env):
    _, sync, monkeypatch = env
    assert sync._record_member_pending("github", "github:acme/R", "alice", "added")
    monkeypatch.setenv("GRAPE_AUTHZ_SYNC_DEBOUNCE_SECONDS", "0")
    monkeypatch.setattr(sync, "list_user_sync_candidates", lambda uid: [])
    monkeypatch.setattr(sync, "_user_provider_logins",
                        lambda uid: {("github", "alice")})
    jobs, calls = [], []
    monkeypatch.setattr(sync, "_spawn_async", lambda fn, name: jobs.append(fn))
    monkeypatch.setattr(sync, "sync_user_repo",
                        lambda uid, rk, *, trigger="": calls.append(
                            (uid, rk, trigger)) or {"state": "ok"})
    assert sync.enqueue_user_candidates("uid-1", trigger="login") is True
    jobs[0]()
    assert calls == [("uid-1", "github:acme/R", "member-pending:added")]
    assert sync._list_member_pending() == []


def test_webhook_inbox_consumes_member_event_without_pipeline(monkeypatch):
    from src.domains.authz import vcs_role_sync as sync
    from src.domains.runtime import webhook_inbox as wi

    handled = []
    monkeypatch.setattr(wi, "is_still_hosted", lambda rk: True)
    monkeypatch.setattr(wi, "finish_claim",
                        lambda item_id, owner, *, ok, error="": {
                            "id": item_id, "status": "consumed" if ok else "failed"})
    monkeypatch.setattr(sync, "handle_member_event",
                        lambda provider, rk, eh, payload: handled.append(
                            (provider, rk, eh, payload.get("action"))
                        ) or {"handled": True, "enqueued": True})
    item = {
        "id": "in1", "repo_key": "github:acme/R", "provider": "github",
        "event_header": "membership",
        "payload": json.dumps({"action": "added", "member": {"login": "alice"}}),
        "headers": "{}",
    }

    def no_pipeline(*a, **k):
        raise AssertionError("pipeline must not run for member event")

    res = wi._consume_one(item, "owner", pipeline=no_pipeline)
    assert handled == [("github", "github:acme/R", "membership", "added")]
    assert res["status"] == "consumed"


def test_probe_and_reconcile_emit_spans(env, monkeypatch):
    _, sync, _ = env
    import src.kernel.otel as otel

    rec = []

    class _Ctx:
        def __init__(self, name):
            self.name = name

        def __enter__(self):
            rec.append(self.name)
            return None

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(otel, "feature_span",
                        lambda name, attrs=None: _Ctx(name))
    monkeypatch.setattr(otel, "external_call_span",
                        lambda kind, target, attrs=None: _Ctx(f"ext:{kind} {target}"))
    monkeypatch.setattr(sync, "list_backfill_candidates", lambda: [])
    sync.reconcile_vcs_roles()
    assert "vcs.sync.reconcile" in rec

    monkeypatch.setattr("src.domains.mgmt.user.db.get_user_platform_token",
                        lambda uid, prov: "tok")
    monkeypatch.setattr(
        "src.domains.mgmt.auth.grape_account_db.get_user_identities_with_tokens",
        lambda uid: [{"provider": "github", "external_login": "alice",
                      "access_token": "tok"}])
    monkeypatch.setattr(
        "src.domains.mgmt.user.repo_manager.vcs_user_permission_status",
        lambda *a, **k: {"state": "ok", "role": "developer", "access_level": 30})
    sync.probe_snapshot("u1", "github:acme/R")
    assert "ext:vcs github:acme/R" in rec