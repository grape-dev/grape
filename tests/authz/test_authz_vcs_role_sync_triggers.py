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


def test_authz_db_target_uses_mgmt_dsn_in_lib_topology(monkeypatch):
    from src.domains.authz import db as azdb

    monkeypatch.delenv("GRAPE_AUTHZ_DSN", raising=False)
    monkeypatch.delenv("GRAPE_AUTHZ_DB", raising=False)
    monkeypatch.setenv("GRAPE_DOMAIN_LIB", "1")
    monkeypatch.setenv("GRAPE_DSN_MGMT", "mysql://u:p@db/grape_mgmt")
    assert azdb.target() == "mysql://u:p@db/grape_mgmt"


def test_authz_db_target_fails_closed_when_lib_topology_missing_mgmt_dsn(monkeypatch):
    from src.domains.authz import db as azdb

    monkeypatch.delenv("GRAPE_AUTHZ_DSN", raising=False)
    monkeypatch.delenv("GRAPE_AUTHZ_DB", raising=False)
    monkeypatch.setenv("GRAPE_DOMAIN_LIB", "1")
    monkeypatch.delenv("GRAPE_DSN_MGMT", raising=False)
    with pytest.raises(RuntimeError, match="GRAPE_DSN_MGMT"):
        azdb.target()


def test_webhook_inbox_member_event_delegated_without_mgmt_call_or_pipeline(monkeypatch):
    from src.domains.runtime import webhook_inbox as wi
    from src.kernel.gsb import provider

    def _forbidden_get_service(name):
        raise AssertionError("runtime must not call mgmt service")

    finishes = []
    monkeypatch.setattr(provider, "get_service", _forbidden_get_service)
    monkeypatch.setattr(wi, "is_still_hosted", lambda rk: True)
    monkeypatch.setattr(wi, "finish_claim",
                        lambda item_id, owner, *, ok, error="": finishes.append(
                            (item_id, owner, ok, error)
                        ) or {"id": item_id, "status": "consumed" if ok else "failed"})
    item = {
        "id": "in1", "repo_key": "github:acme/R", "provider": "github",
        "event_header": "membership",
        "payload": json.dumps({"action": "added", "member": {"login": "alice"}}),
        "headers": "{}",
    }

    def no_pipeline(*a, **k):
        raise AssertionError("pipeline must not run for member event")

    res = wi._consume_one(item, "owner", pipeline=no_pipeline)
    assert finishes == [("in1", "owner", True, "delegated: mgmt authz event")]
    assert res["status"] == "consumed"


def test_mgmt_webhook_consumer_handles_member_event(env, monkeypatch):
    _, sync, _ = env
    from src.domains.runtime import public as runtime_public

    calls = []
    monkeypatch.setattr(sync, "enqueue_sync",
                        lambda uid, rk, *, trigger="": calls.append(
                            (uid, rk, trigger)) or True)
    monkeypatch.setattr(
        "src.domains.mgmt.public.resolve_user_id_by_platform_login",
        lambda provider, login: "uid-1" if (provider, login) == ("github", "alice") else 0,
    )
    monkeypatch.setattr(
        runtime_public, "scan_webhook_inbox_events",
        lambda **kwargs: {"events": [{
            "id": "evt-1", "repo_key": "github:acme/R", "provider": "github",
            "event_header": "membership",
            "payload": json.dumps({"action": "added", "member": {"login": "alice"}}),
            "created_at": "2026-12-25T08:00:00+00:00",
        }], "cursor": ["2026-12-25T08:00:00+00:00", "evt-1"],
            "scanned": 1, "has_more": False})
    res = sync.consume_webhook_events(limit=10)
    assert res["processed"] == 1 and res["handled"] == 1
    assert calls == [("uid-1", "github:acme/R", "webhook-member:added")]
    assert sync._meta_get("vcs_role_webhook_cursor_id") == "evt-1"


def test_rename_webhook_does_not_touch_authz_or_mgmt_service(monkeypatch):
    from src.domains.runtime.routes import webhook as wh
    from src.kernel import repo_migrate, repo_rename
    from src.kernel.gsb import provider

    def _forbidden_get_service(name):
        raise AssertionError("runtime must not call mgmt service")

    monkeypatch.setattr(provider, "get_service", _forbidden_get_service)
    monkeypatch.setattr(repo_migrate, "migrate_repo_key", lambda *a, **k: {"tables": 1})
    monkeypatch.setattr(repo_rename, "remember_rename", lambda *a, **k: None)
    payload = {
        "action": "renamed",
        "repository": {"id": 1, "full_name": "acme/New", "name": "New",
                       "owner": {"login": "acme"}},
        "changes": {"repository": {"name": {"from": "Old"}}},
    }
    res = wh._handle_repo_renamed(payload, "gitcode")
    assert res["status"] == "repo_renamed"
    assert "authz_migrated" not in res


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
                            "state": "ok", "vcs_role": "developer",
                            "target": "repo-developer",
                            "action": "synced", "granted": True, "revoked": [],
                            "manual_override": False})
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


def test_webhook_inbox_runs_pipeline_for_non_authz_event(monkeypatch):
    from src.domains.runtime import webhook_inbox as wi

    handled = []
    monkeypatch.setattr(wi, "is_still_hosted", lambda rk: True)
    monkeypatch.setattr(wi, "finish_claim",
                        lambda item_id, owner, *, ok, error="": {
                            "id": item_id, "status": "consumed" if ok else "failed"})
    item = {
        "id": "in1", "repo_key": "github:acme/R", "provider": "github",
        "event_header": "issues",
        "payload": json.dumps({"action": "opened", "issue": {"number": 1}}),
        "headers": "{}",
    }

    def pipeline(body, headers, **kwargs):
        handled.append((kwargs.get("repo_key_override"), kwargs.get("account")))

    res = wi._consume_one(item, "owner", pipeline=pipeline)
    assert handled == [("github:acme/R", "acme/R")]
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


def test_member_webhook_routes_persist_inbox_for_both_providers(monkeypatch):
    import asyncio

    from starlette.requests import Request

    from src.domains.runtime.routes import webhook as wh

    persisted = []
    monkeypatch.setattr(wh, "_webhook_config",
                        lambda repo, provider: {"webhook_token": "tok"})
    monkeypatch.setattr(wh, "persist_webhook_event",
                        lambda rk, prov, eh, body, headers: persisted.append(
                            (rk, prov, eh)
                        ) or {"id": f"in-{prov}", "duplicate": False})

    body = json.dumps({"action": "added", "member": {"login": "alice"},
                       "repository": {"full_name": "acme/R"}}).encode()
    scope = {
        "type": "http", "method": "POST", "path": "/webhook/gitcode",
        "headers": [(b"x-gitcode-token", b"tok"), (b"x-gitcode-event", b"member")],
        "client": ("127.0.0.1", 1234), "query_string": b"",
    }
    gitcode = asyncio.run(wh._gitcode_webhook_impl(Request(scope), body))
    assert gitcode["status"] == "ok" and gitcode["event_type"] == "member"
    assert gitcode["inbox_id"] == "in-gitcode"
    assert persisted[0] == ("gitcode:acme/R", "gitcode", "member")

    github = asyncio.run(wh._process_github_webhook(
        body, {"X-GitHub-Event": "membership", "X-GitHub-Token": "tok"}))
    assert github["status"] == "ok" and github["event_type"] == "membership"
    assert github["inbox_id"] == "in-github"
    assert persisted[1] == ("github:acme/R", "github", "membership")


def test_org_bind_and_transfer_enqueue_repo_users(env):
    from src.domains.mgmt.routes import org_repos

    _, sync, monkeypatch = env
    calls = []
    monkeypatch.setattr(sync, "enqueue_repo_users",
                        lambda rk, *, trigger="", extra_users=(): calls.append(
                            (rk, trigger, list(extra_users or []))))
    monkeypatch.setattr(org_repos, "_require_repo_maintainer", lambda *a, **k: None)
    monkeypatch.setattr(org_repos, "get_managed_repo_binding", lambda rk: {
        "repo_key": rk, "org_id": "", "is_org_repo": 0,
        "repo_owner": "acme", "repo_name": "R", "full_name": "acme/R"})
    monkeypatch.setattr(org_repos, "is_org_personal", lambda oid: False)
    monkeypatch.setattr(org_repos, "org_exists", lambda oid: False)
    monkeypatch.setattr(org_repos, "_resolve_analysis_branch", lambda rk, req="": "main")
    monkeypatch.setattr(org_repos, "bind_managed_repo_to_org", lambda *a, **k: "ok")
    monkeypatch.setattr(org_repos, "log_audit", lambda *a, **k: None)
    monkeypatch.setattr(org_repos, "_schedule_context_sync", lambda *a, **k: None)
    monkeypatch.setattr(org_repos, "_schedule_repo_map_analysis", lambda *a, **k: None)

    user = {"id": 7}
    org_repos._bind_one({"id": "org-1"}, "org-1", user, "gitcode:acme/R")
    assert calls == [("gitcode:acme/R", "org-bind", [7])]

    monkeypatch.setattr(org_repos, "_require_team_org",
                        lambda oid: {"id": oid, "max_repos": 10})
    monkeypatch.setattr(org_repos, "_require_admin", lambda *a, **k: "owner")
    monkeypatch.setattr(org_repos, "_normalize_repo_key",
                        lambda body: "gitcode:acme/R")
    monkeypatch.setattr(org_repos, "_binding_or_404", lambda rk, oid: {
        "repo_key": rk, "org_id": oid, "is_org_repo": 0,
        "repo_owner": "acme", "repo_name": "R", "full_name": "acme/R"})
    monkeypatch.setattr(org_repos, "transfer_managed_repo_to_org",
                        lambda *a, **k: "transferred")
    import src.domains.mgmt.org_analysis as org_analysis
    monkeypatch.setattr(org_analysis, "ensure_analysis_automation",
                        lambda *a, **k: None)

    result = org_repos.transfer_repo(
        "org-1", "gitcode:acme/R",
        org_repos.TransferRepoBody(target_org_id="org-2"), user)
    assert result["repo_key"] == "gitcode:acme/R"
    assert calls[1] == ("gitcode:acme/R", "org-transfer", [7])


def test_scheduler_starts_cycles_and_drains_inflight_batch(env, monkeypatch):
    import asyncio
    import threading

    _, sync, _ = env
    monkeypatch.setenv("GRAPE_AUTHZ_SYNC_RECONCILE_INITIAL_DELAY_SECONDS", "0")
    monkeypatch.setattr(sync, "_SYNC_TASKS", set())
    started, release, drained = threading.Event(), threading.Event(), threading.Event()
    cycles = []

    def reconcile():
        cycles.append("reconcile")
        started.set()
        release.wait(2)
        drained.set()

    monkeypatch.setattr(sync, "reconcile_vcs_roles", reconcile)
    monkeypatch.setattr(sync, "sync_status",
                        lambda: {"ok": True, "alerts": [], "coverage": 1.0})

    async def _main():
        task = sync.start_vcs_role_sync_scheduler(interval=3600)
        assert task is not None and task in sync._SYNC_TASKS
        for _ in range(300):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set() and cycles == ["reconcile"]
        asyncio.get_running_loop().call_later(0.1, release.set)
        await sync.stop_vcs_role_sync_scheduler()
        assert drained.is_set()
        assert sync._SYNC_TASKS == set()

    asyncio.run(_main())


def test_sync_status_updates_observability_gauges(env, monkeypatch):
    _, sync, _ = env
    from src.domains.authz import observability as obs

    values = {key: [] for key in obs._VCS_SYNC_ANCHORS}

    class _Gauge:
        def __init__(self, key):
            self.key = key

        def set(self, value):
            values[self.key].append(value)

    monkeypatch.setattr(obs, "_VCS_SYNC_GAUGES",
                        {key: _Gauge(key) for key in obs._VCS_SYNC_ANCHORS})
    monkeypatch.setattr(sync, "list_backfill_candidates", lambda: [
        {"uid": "u1", "repo_key": "gitcode:acme/R", "scope": "org:acme/repo:R"}])
    sync.apply_snapshot("u1", "gitcode:acme/R",
                        {"state": "ok", "vcs_role": "developer"})
    sync._meta_set("vcs_role_sync_last_run_at",
                   time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    sync._meta_set("vcs_role_sync_last_result", "ok")
    status = sync.sync_status()
    assert status["ok"] is True and status["coverage"] == 1.0
    assert values["coverage"][-1] == 1.0
    assert values["pending"][-1] == 0.0
    assert values["unknown_ratio"][-1] == 0.0
    assert values["ok"][-1] == 1.0
    assert values["last_run_timestamp"][-1] > 0.0


def test_refresh_endpoint_scope_is_user_or_admin(env, monkeypatch):
    _, sync, monkeypatch = env
    from src.api.deps import require_no_session_token_or_admin
    from src.api.openapi import token_scope
    from src.domains.mgmt.routes import repos as repos_route

    routes = [r for r in repos_route.router.routes
              if getattr(r, "operation_id", "") == "repos_vcs_role_refresh"]
    assert routes and token_scope(routes[0]) == "user_or_admin"
    with pytest.raises(HTTPException) as exc:
        require_no_session_token_or_admin({"auth_type": "session_token"})
    assert exc.value.status_code == 403
    assert require_no_session_token_or_admin({"token_type": "admin"})["token_type"] == "admin"

    monkeypatch.setattr(repos_route, "resolve_managed_repo_key",
                        lambda owner, repo: "gitcode:acme/R")
    monkeypatch.setattr(repos_route, "log_audit", lambda *a, **k: None)
    monkeypatch.setattr(sync, "refresh_user_role",
                        lambda uid, rk, *, trigger="manual": {
                            "state": "ok", "vcs_role": "developer", "target": "repo-developer",
                            "action": "synced", "granted": True, "revoked": [],
                            "manual_override": False})
    admin = {"id": "7", "token_type": "admin"}
    res = repos_route.refresh_repo_vcs_role(
        "acme", "R", repos_route.VcsRoleRefreshBody(user_id="u2"), "", admin)
    assert res["vcs_role"] == "developer" and res["target_user_id"] == "u2"


def test_snapshot_persists_without_user_repos_row_and_refresh_uses_probe(env, monkeypatch):
    _, sync, _ = env
    from src.domains.mgmt.routes import repos as repos_route
    from src.domains.mgmt.user import db as user_db

    uid, rk = "snap-norow", "gitcode:snap/R"
    with user_db.db_lock:
        user_db.db.execute("DELETE FROM user_repos WHERE user_id=? AND repo_key=?",
                           (uid, rk))
        user_db._mg_db.commit()
    assert sync.save_snapshot(uid, rk, {"state": "ok", "vcs_role": "developer"}) is True
    with user_db.db_lock:
        row = user_db.db.execute(
            "SELECT 1 FROM user_repos WHERE user_id=? AND repo_key=?", (uid, rk)).fetchone()
    assert row is None
    assert sync.get_snapshot(uid, rk)["vcs_role"] == "developer"

    monkeypatch.setattr(repos_route, "resolve_managed_repo_key",
                        lambda owner, repo: "gitcode:acme/R")
    monkeypatch.setattr(repos_route, "_require_repo_access", lambda *a, **k: None)
    monkeypatch.setattr(repos_route, "log_audit", lambda *a, **k: None)
    monkeypatch.setattr(sync, "probe_snapshot",
                        lambda uid, rk: {"state": "ok", "vcs_role": "maintainer"})
    res = repos_route.refresh_repo_vcs_role(
        "acme", "R", None, "", {"id": "u-refresh", "auth_type": "jwt"})
    assert res["vcs_role"] == "maintainer" and res["vcs_status"] == "known"
    assert sync.get_snapshot("u-refresh", "gitcode:acme/R")["vcs_role"] == "maintainer"


def test_denied_snapshot_without_user_repos_row_is_terminal(env, monkeypatch):
    _, sync, _ = env

    monkeypatch.setattr(sync, "list_backfill_candidates", lambda: [
        {"uid": "snap-denied", "repo_key": "gitcode:acme/R", "scope": "org:acme/repo:R"}])
    sync.save_snapshot("snap-denied", "gitcode:acme/R", {"state": "denied"})
    sync._meta_set("vcs_role_sync_last_run_at",
                   time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    sync._meta_set("vcs_role_sync_last_result", "ok")
    status = sync.sync_status()
    assert status["denied"] == 1 and status["pending"] == 0


def test_scheduler_clamps_non_finite_interval_and_initial(env, monkeypatch):
    _, sync, _ = env
    import src.domains.mgmt.user.periodic_worker as pw

    captured = []
    monkeypatch.setattr(pw, "run_periodic_loop",
                        lambda label, interval, initial, cycle: captured.append(
                            (interval, initial)))
    monkeypatch.setattr(pw, "start_periodic_task",
                        lambda name, factory, tasks, label: factory())
    for bad in (float("nan"), float("inf"), float("-inf"), 0, -5):
        monkeypatch.setenv("GRAPE_AUTHZ_SYNC_RECONCILE_INITIAL_DELAY_SECONDS", "inf")
        sync.start_vcs_role_sync_scheduler(interval=bad)
    for bad_initial in ("nan", "inf", "-5"):
        monkeypatch.setenv("GRAPE_AUTHZ_SYNC_RECONCILE_INITIAL_DELAY_SECONDS", bad_initial)
        sync.start_vcs_role_sync_scheduler(interval=300)
    assert captured and all((i, s) == (300.0, 0.0) for i, s in captured)


def test_rename_webhook_runtime_persists_and_mgmt_consumer_migrates_scope(env, monkeypatch):
    service, sync, _ = env
    from src.domains.runtime import public as runtime_public
    old_rk, new_rk = "gitcode:acme/Old", "gitcode:acme/New"
    old_scope, new_scope = "org:acme/repo:Old", "org:acme/repo:New"
    monkeypatch.setattr(sync, "repo_scope_for",
                        lambda rk: new_scope if str(rk).endswith("/New") else old_scope)
    service.upsert_subject("grape:u1", "human")
    service.grant("grape:u1", "repo-developer", old_scope, granted_by="vcs-role-sync")
    sync.save_snapshot("u1", old_rk, {"state": "ok", "vcs_role": "developer"})
    audits = []
    monkeypatch.setattr(service, "_audit_change",
                        lambda event_type, detail: audits.append((event_type, detail)))
    calls = []
    monkeypatch.setattr(sync, "enqueue_repo_users",
                        lambda rk, *, trigger="", extra_users=(): calls.append(
                            (rk, trigger, list(extra_users or []))))
    monkeypatch.setattr("src.kernel.repo_migrate.migrate_repo_key",
                        lambda *a, **k: {"tables": 1})
    monkeypatch.setattr("src.kernel.repo_rename.remember_rename",
                        lambda *a, **k: None)
    from src.domains.runtime.routes import webhook as wh

    payload = {
        "action": "renamed",
        "repository": {"id": 1, "full_name": "acme/New", "name": "New",
                       "owner": {"login": "acme"}},
        "changes": {"repository": {"name": {"from": "Old"}}},
    }
    res = wh._handle_repo_renamed(payload, "gitcode")
    assert res["status"] == "repo_renamed"
    assert calls == []
    assert _sync_codes(service, "u1", old_scope) == {
        "repo-developer": "vcs-role-sync"}
    assert sync.get_snapshot("u1", old_rk)["vcs_role"] == "developer"

    monkeypatch.setattr(
        runtime_public, "scan_webhook_inbox_events",
        lambda **kwargs: {"events": [{
            "id": "evt-rename-1", "repo_key": old_rk, "provider": "gitcode",
            "event_header": "repository", "payload": json.dumps(payload),
            "created_at": "2026-12-25T08:00:00+00:00",
        }], "cursor": ["2026-12-25T08:00:00+00:00", "evt-rename-1"],
            "scanned": 1, "has_more": False})
    consumed = sync.consume_webhook_events(limit=10)
    assert consumed["handled"] == 1
    assert calls == [(new_rk, "org-rename", [])]
    assert _sync_codes(service, "u1", old_scope) == {}
    assert _sync_codes(service, "u1", new_scope) == {
        "repo-developer": "vcs-role-sync"}
    assert sync.get_snapshot("u1", old_rk) is None
    assert sync.get_snapshot("u1", new_rk)["vcs_role"] == "developer"
    migrated = [d for et, d in audits if et == "authz_binding_migrated"]
    assert migrated == [{
        "repo_key": new_rk, "old_repo_key": old_rk,
        "old_scope": old_scope, "new_scope": new_scope,
        "snapshots": 1, "bindings": 1, "conflicts": 0,
        "operator_id": "system", "operator_type": "system",
        "operator_source": "system:vcs_role_sync",
    }]
    from src.domains.mgmt.auth.audit import EVENT_TYPES

    assert "authz_binding_migrated" in EVENT_TYPES


def test_candidate_scan_failure_fails_closed(env, monkeypatch):
    _, sync, _ = env

    def _boom():
        raise sync.CandidateScanError("scan failed")

    monkeypatch.setattr(sync, "list_backfill_candidates", _boom)
    status = sync.sync_status()
    assert status["ok"] is False
    assert "candidate_scan_failed" in status["alerts"]
    assert sync.enforce_gate(status)["ok"] is False
    rec = sync.reconcile_vcs_roles()
    assert rec["failed"] == 1 and rec["error"] == "candidate_scan_failed"
    assert sync._meta_get("vcs_role_sync_last_result") == "failed"


def test_status_binding_scan_failure_fails_closed(env, monkeypatch):
    _, sync, _ = env
    monkeypatch.setattr(sync, "list_backfill_candidates", lambda: [])

    class _Broken:
        def execute(self, *a, **k):
            raise RuntimeError("authz db down")

        def commit(self):
            pass

    monkeypatch.setattr(sync.db, "conn", lambda: _Broken())
    status = sync.sync_status()
    assert status["ok"] is False
    assert "candidate_scan_failed" in status["alerts"]
    assert sync.enforce_gate(status)["ok"] is False


def test_status_snapshot_table_failure_fails_closed(env, monkeypatch):
    _, sync, _ = env
    monkeypatch.setattr(sync, "list_backfill_candidates", lambda: [])
    real_conn = sync.db.conn()

    class _SnapshotsDown:
        def execute(self, sql, params=()):
            if "grape_t_auth_vcs_snapshot" in sql:
                raise RuntimeError("snapshot table down")
            return real_conn.execute(sql, params)

        def commit(self):
            return real_conn.commit()

    monkeypatch.setattr(sync.db, "conn", lambda: _SnapshotsDown())
    status = sync.sync_status()
    assert status["ok"] is False
    assert "snapshot_scan_failed" in status["alerts"]
    assert sync.enforce_gate(status)["ok"] is False


def test_status_snapshot_state_mgmt_failure_fails_closed(env, monkeypatch):
    _, sync, _ = env
    monkeypatch.setattr(sync, "list_backfill_candidates", lambda: [])
    from src.domains.mgmt import public as mgmt_public

    def _read_all(name, params=()):
        if name == "vcs_sync_user_repo_states":
            raise RuntimeError("mgmt down")
        return []

    monkeypatch.setattr(mgmt_public, "read_all_any", _read_all)
    status = sync.sync_status()
    assert status["ok"] is False
    assert "snapshot_scan_failed" in status["alerts"]
    assert sync.enforce_gate(status)["ok"] is False


def test_list_backfill_candidates_resolves_scope_once_per_repo(env, monkeypatch):
    _, sync, _ = env
    from src.domains.mgmt import public as mgmt_public

    def _read_all(name, params=()):
        if name == "vcs_sync_backfill_pairs_user":
            return [("gitcode:acme/R", "u1"), ("gitcode:acme/R", "u2"),
                    ("github:octo/X", "u1")]
        return []

    monkeypatch.setattr(mgmt_public, "read_all_any", _read_all)
    scopes = {"gitcode:acme/R": "org:acme/repo:R",
              "github:octo/X": "org:octo/repo:X"}
    calls: list[str] = []

    def _scope(rk):
        calls.append(rk)
        return scopes[rk]

    monkeypatch.setattr(sync, "repo_scope_for", _scope)
    candidates = sync.list_backfill_candidates()
    assert sorted(calls) == ["gitcode:acme/R", "github:octo/X"]
    assert [(c["uid"], c["repo_key"], c["scope"]) for c in candidates] == [
        ("u1", "gitcode:acme/R", "org:acme/repo:R"),
        ("u1", "github:octo/X", "org:octo/repo:X"),
        ("u2", "gitcode:acme/R", "org:acme/repo:R"),
    ]

def test_batch_repo_key_resolution_queries_once_per_scope_family(env, monkeypatch):
    import contextlib

    from src.kernel import db_registry

    _, sync, _ = env
    calls = []

    class _Cursor:
        def execute(self, sql, params=()):
            self._sql = " ".join(sql.split())
            calls.append((self._sql, tuple(params or ())))
            return self

        def fetchall(self):
            if "JOIN organization" in self._sql:
                return [("github:acme/personal", "personal", "org-p")]
            return [("gitcode:acme/R", "R", "org-t")]

        def fetchone(self):
            return None

    @contextlib.contextmanager
    def _cursor(domain):
        assert domain == "mgmt"
        yield _Cursor()

    monkeypatch.setattr(db_registry, "uses_own_dsn", lambda _d: True)
    monkeypatch.setattr(db_registry, "route_of", lambda _d: "domain")
    monkeypatch.setattr(db_registry, "cursor", _cursor)

    scopes = ["org:org-t/repo:R", "org:org-t/repo:R",
              "org:org-p/repo:personal", "bad-scope"]
    out = sync._repo_keys_for_scopes(scopes)
    assert out == {"org:org-t/repo:R": "gitcode:acme/R",
                   "org:org-p/repo:personal": "github:acme/personal"}
    assert len(calls) == 2
    assert calls[1][1] == ("personal", "org-p")


def test_vcs_sync_mgmt_access_uses_mgmt_domain_connection(env, monkeypatch):
    import contextlib

    from src.kernel import db_registry

    _, sync, _ = env
    executed = []

    class _Cursor:
        def execute(self, sql, params=()):
            self._sql = " ".join(sql.split())
            executed.append(self._sql)
            return self

        def fetchall(self):
            if self._sql.startswith("SELECT DISTINCT repo_key, user_id"):
                return [("gitcode:acme/R", "u1")]
            return []

        def fetchone(self):
            if self._sql.startswith("SELECT vcs_role, vcs_role_state, vcs_role_at"):
                return ("developer", "ok", "2026-12-24T00:00:00Z")
            return None

    @contextlib.contextmanager
    def _cursor(domain):
        assert domain == "mgmt"
        yield _Cursor()

    monkeypatch.setattr(db_registry, "uses_own_dsn", lambda _d: True)
    monkeypatch.setattr(db_registry, "route_of", lambda _d: "domain")
    monkeypatch.setattr(db_registry, "cursor", _cursor)

    assert sync.save_snapshot("u1", "gitcode:acme/R",
                              {"state": "ok", "vcs_role": "developer"}) is True
    assert sync.get_snapshot("u2", "gitcode:acme/R")["vcs_role"] == "developer"
    assert [c["uid"] for c in sync.list_backfill_candidates()] == ["u1"]
    assert any(sql.startswith("UPDATE user_repos") for sql in executed)
    assert any(sql.startswith("SELECT vcs_role, vcs_role_state, vcs_role_at") for sql in executed)


def test_org_bind_migrates_old_scope_authz_before_sync(env):
    from src.domains.mgmt.routes import org_repos

    service, sync, monkeypatch = env
    old_scope = "org:acme/repo:R"
    new_scope = "org:org-1/repo:R"
    service.upsert_subject("grape:u1", "human")
    service.grant("grape:u1", "repo-developer", old_scope,
                  granted_by="vcs-role-sync")
    sync.save_snapshot("u1", "gitcode:acme/R", {"state": "ok", "vcs_role": "developer"})

    order = []
    original_migrate = sync.migrate_scope_authz

    def record_migrate(old, new):
        order.append(("migrate", old, new))
        return original_migrate(old, new)

    monkeypatch.setattr(sync, "migrate_scope_authz", record_migrate)
    monkeypatch.setattr(sync, "enqueue_repo_users",
                        lambda rk, *, trigger="", extra_users=(): order.append(
                            ("enqueue", rk, trigger, list(extra_users or []))))
    monkeypatch.setattr(org_repos, "_require_repo_maintainer", lambda *a, **k: None)
    monkeypatch.setattr(org_repos, "get_managed_repo_binding", lambda rk: {
        "repo_key": rk, "org_id": "", "is_org_repo": 0,
        "repo_owner": "acme", "repo_name": "R", "full_name": "acme/R"})
    monkeypatch.setattr(org_repos, "is_org_personal", lambda oid: False)
    monkeypatch.setattr(org_repos, "org_exists", lambda oid: False)
    monkeypatch.setattr(org_repos, "_resolve_analysis_branch", lambda rk, req="": "main")
    monkeypatch.setattr(org_repos, "bind_managed_repo_to_org",
                        lambda *a, **k: "ok" or (service._bump()))
    monkeypatch.setattr(org_repos, "log_audit", lambda *a, **k: None)
    monkeypatch.setattr(org_repos, "_schedule_context_sync", lambda *a, **k: None)
    monkeypatch.setattr(org_repos, "_schedule_repo_map_analysis", lambda *a, **k: None)

    org_repos._bind_one({"id": "org-1"}, "org-1", {"id": 7}, "gitcode:acme/R")
    assert order[0] == ("migrate", old_scope, new_scope)
    assert order[1] == ("enqueue", "gitcode:acme/R", "org-bind", [7])
    assert _sync_codes(service, "u1", old_scope) == {}
    assert _sync_codes(service, "u1", new_scope) == {
        "repo-developer": "vcs-role-sync"}


def test_org_transfer_migrates_old_scope_authz_before_sync(env):
    from src.domains.mgmt.routes import org_repos

    service, sync, monkeypatch = env
    old_scope = "org:org-1/repo:R"
    new_scope = "org:org-2/repo:R"
    monkeypatch.setattr(sync, "repo_scope_for", lambda rk: old_scope)
    service.upsert_subject("grape:u1", "human")
    service.grant("grape:u1", "repo-admin", old_scope, granted_by="vcs-role-sync")
    sync.save_snapshot("u1", "gitcode:acme/R", {"state": "ok", "vcs_role": "admin"})

    order = []
    original_migrate = sync.migrate_scope_authz

    def record_migrate(old, new):
        order.append(("migrate", old, new))
        return original_migrate(old, new)

    monkeypatch.setattr(sync, "migrate_scope_authz", record_migrate)
    monkeypatch.setattr(sync, "enqueue_repo_users",
                        lambda rk, *, trigger="", extra_users=(): order.append(
                            ("enqueue", rk, trigger, list(extra_users or []))))
    monkeypatch.setattr(org_repos, "_require_team_org",
                        lambda oid: {"id": oid, "max_repos": 10})
    monkeypatch.setattr(org_repos, "_require_admin", lambda *a, **k: "owner")
    monkeypatch.setattr(org_repos, "_normalize_repo_key",
                        lambda body: "gitcode:acme/R")
    monkeypatch.setattr(org_repos, "_binding_or_404", lambda rk, oid: {
        "repo_key": rk, "org_id": oid, "is_org_repo": 0,
        "repo_owner": "acme", "repo_name": "R", "full_name": "acme/R"})
    monkeypatch.setattr(org_repos, "_require_repo_maintainer", lambda *a, **k: None)
    monkeypatch.setattr(org_repos, "transfer_managed_repo_to_org",
                        lambda *a, **k: "transferred")
    monkeypatch.setattr(org_repos, "get_managed_repo_binding", lambda rk: {
        "repo_key": rk, "org_id": "org-2", "is_org_repo": 0,
        "repo_owner": "acme", "repo_name": "R", "full_name": "acme/R"})
    monkeypatch.setattr(org_repos, "log_audit", lambda *a, **k: None)
    monkeypatch.setattr(org_repos, "_schedule_context_sync", lambda *a, **k: None)
    import src.domains.mgmt.org_analysis as org_analysis
    monkeypatch.setattr(org_analysis, "ensure_analysis_automation",
                        lambda *a, **k: None)

    org_repos.transfer_repo(
        "org-1", "gitcode:acme/R",
        org_repos.TransferRepoBody(target_org_id="org-2"), {"id": 7})
    assert order[0] == ("migrate", old_scope, new_scope)
    assert order[1] == ("enqueue", "gitcode:acme/R", "org-transfer", [7])
    assert _sync_codes(service, "u1", old_scope) == {}
    assert _sync_codes(service, "u1", new_scope) == {
        "repo-admin": "vcs-role-sync"}


def test_manual_refresh_resolves_repo_key_by_query_provider(env):
    _, sync, monkeypatch = env
    from src.domains.mgmt.routes import repos as repos_route

    resolved = []
    refreshed = []
    monkeypatch.setattr(
        repos_route, "resolve_managed_repo_key",
        lambda owner, repo, provider="": resolved.append((owner, repo, provider))
        or "github:acme/R")
    monkeypatch.setattr(repos_route, "_require_repo_access", lambda *a, **k: None)
    monkeypatch.setattr(repos_route, "log_audit", lambda *a, **k: None)
    monkeypatch.setattr(sync, "refresh_user_role",
                        lambda uid, rk, *, trigger="manual": refreshed.append(
                            (uid, rk, trigger)) or {
                            "state": "ok", "vcs_role": "developer",
                            "target": "repo-developer", "action": "synced",
                            "granted": True, "revoked": [], "manual_override": False})

    res = repos_route.refresh_repo_vcs_role(
        "acme", "R", None, "github", {"id": "u1", "auth_type": "jwt"})
    assert resolved == [("acme", "R", "github")]
    assert refreshed == [("u1", "github:acme/R", "manual")]
    assert res["provider"] == "github"
    assert res["repo_key"] == "github:acme/R"


def test_password_login_enqueues_vcs_role_backfill(monkeypatch):
    from types import SimpleNamespace

    from src.domains.mgmt.routes import grape_auth

    calls = []
    monkeypatch.setattr(grape_auth, "_get_client_ip", lambda request: "127.0.0.1")
    monkeypatch.setattr(grape_auth, "_get_request_lang", lambda request, lang="": "zh")
    monkeypatch.setattr(grape_auth.login_throttle, "check_throttle",
                        lambda identifier, ip: {"allowed": True})
    monkeypatch.setattr(grape_auth.login_throttle, "clear_failures", lambda *a, **k: None)
    monkeypatch.setattr(grape_auth, "verify_grape_account", lambda identifier, password: {
        "id": "u-login", "username": "alice", "status": 1, "token_version": 0})
    monkeypatch.setattr(grape_auth, "_ensure_personal_org", lambda *a, **k: None)
    monkeypatch.setattr(grape_auth, "_issue_jwt", lambda *a, **k: ("access", "refresh"))
    monkeypatch.setattr(grape_auth, "_set_refresh_cookie", lambda *a, **k: None)
    monkeypatch.setattr(grape_auth, "update_last_login_at", lambda *a, **k: None)
    monkeypatch.setattr(grape_auth.auth_audit, "log_audit", lambda *a, **k: None)
    monkeypatch.setattr(
        "src.domains.authz.vcs_role_sync.enqueue_user_candidates",
        lambda uid, *, trigger="login": calls.append((uid, trigger)) or True,
    )
    request = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"),
                              headers={"Accept-Language": "zh"})
    res = grape_auth.login(
        grape_auth.LoginBody(identifier="alice", password="pw"), request, SimpleNamespace())
    assert res["token"] == "access"
    assert calls == [("u-login", "login")]


def test_oauth_login_enqueues_vcs_role_backfill(monkeypatch):
    from src.domains.platform import hooks

    calls = []
    monkeypatch.setattr(hooks, "_run", lambda label, fn: None)
    monkeypatch.setattr(hooks, "_kick_user_projects_refresh", lambda user_id: None)
    monkeypatch.setattr(
        "src.domains.authz.vcs_role_sync.enqueue_user_candidates",
        lambda uid, *, trigger="login": calls.append((uid, trigger)) or True,
    )
    hooks.on_oauth_login("u-oauth", "gitcode")
    assert calls == [("u-oauth", "oauth-login")]


def test_runtime_webhook_paths_do_not_call_mgmt_vcs_role_contract():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    for rel in ("src/domains/runtime/routes/webhook.py",
                "src/domains/runtime/webhook_inbox.py"):
        text = (root / rel).read_text(encoding="utf-8")
        assert "vcs_role_" not in text, rel


def test_consume_webhook_events_dead_letters_poison_event_and_advances(env):
    _, sync, monkeypatch = env
    from src.domains.authz import vcs_role_sync_webhook as wh
    from src.domains.runtime import public as runtime_public

    monkeypatch.setenv("GRAPE_AUTHZ_WEBHOOK_EVENT_MAX_ATTEMPTS", "2")
    bad_row = {
        "id": "evt-bad", "repo_key": "github:acme/R", "provider": "github",
        "event_header": "membership",
        "payload": json.dumps({"action": "added", "member": {"login": "poison"}}),
        "created_at": "2026-12-25T08:00:01+00:00",
    }
    good_row = {
        "id": "evt-good", "repo_key": "github:acme/R", "provider": "github",
        "event_header": "membership",
        "payload": json.dumps({"action": "added", "member": {"login": "alice"}}),
        "created_at": "2026-12-25T08:00:02+00:00",
    }
    rows = [bad_row, good_row]
    scan_cursor = ["2026-12-25T08:00:02+00:00", "evt-good"]
    monkeypatch.setattr(
        runtime_public, "scan_webhook_inbox_events",
        lambda **kwargs: {"events": rows, "cursor": scan_cursor,
                          "scanned": len(rows), "has_more": False})
    handled_ids = []

    def _handle(row):
        if row["id"] == "evt-bad":
            raise RuntimeError("poison payload")
        handled_ids.append(row["id"])
        return {"handled": True}

    monkeypatch.setattr(wh, "_handle_webhook_event_row", _handle)

    first = sync.consume_webhook_events(limit=10)
    assert first["failed"] == 1 and first["dead_lettered"] == 0
    assert first["processed"] == 0
    assert sync._meta_get("vcs_role_webhook_cursor_id") == ""

    second = sync.consume_webhook_events(limit=10)
    assert second["dead_lettered"] == 1
    assert second["processed"] == 2 and second["handled"] == 1
    assert handled_ids == ["evt-good"]
    assert sync._meta_get("vcs_role_webhook_cursor_id") == "evt-good"
    dead_entry = sync._meta_get("vcs_role_webhook_dead:evt-bad")
    assert "poison payload" in dead_entry
    assert sync._meta_get("vcs_role_webhook_dead_total") == "1"

    status = sync.sync_status()
    assert status["webhook_dead_letters"] == 1
    assert "webhook_events_dead_lettered" in status["alerts"]
