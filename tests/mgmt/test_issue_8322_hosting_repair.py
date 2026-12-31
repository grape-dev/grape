from __future__ import annotations

from src.domains.mgmt.user import hosting_alignment as HA

from src.domains.mgmt.user import hosting_repair as HR

import pytest

from src.domains.mgmt.user import repo_ownership as O
from src.domains.mgmt.user import hosting_permission as HP


def _setup_owner(monkeypatch, *, row, orgs=(), role="member", org_info=None,
                 probe=None, token="tok"):
    monkeypatch.setattr(
        "src.domains.mgmt.user.db.get_managed_repo_owner_row_strict",
        lambda rk: row)
    monkeypatch.setattr(
        "src.domains.mgmt.user.org_db.get_org_ids_by_repo_key",
        lambda rk, **_k: list(orgs))
    monkeypatch.setattr(
        "src.domains.mgmt.user.org_db.get_member_role",
        lambda uid, oid: role)
    if org_info is not None:
        monkeypatch.setattr(
            "src.domains.mgmt.user.org_db.get_org_owner_info",
            lambda oid: org_info)
    monkeypatch.setattr(HP, "get_user_token_for", lambda *a, **k: token)
    monkeypatch.setattr(
        HP, "_probe_upstream_repo_admin",
        lambda *a, **k: probe or {"state": "unknown", "reason": "upstream_error"})


def test_can_repair_hosting_allow_matrix(monkeypatch):
    _setup_owner(monkeypatch, row={"host_user_id": "u1", "org_id": ""})
    res = HP.can_repair_hosting({"id": "u1"}, "gitcode:o/r")
    assert res["allowed"] is True and res["reason_code"] == "HOST_SELF"

    _setup_owner(monkeypatch, row={"host_user_id": "u2", "org_id": "org1"},
                 orgs=["org1"], role="admin",
                 probe={"state": "pass", "role": "admin"})
    res = HP.can_repair_hosting({"id": "u1"}, "gitcode:o/r")
    assert res["allowed"] is True
    assert res["reason_code"] == "ORG_ADMIN_AND_UPSTREAM_ADMIN"
    assert "rehost" in res["allowed_actions"]

    _setup_owner(monkeypatch, row={"host_user_id": "", "org_id": "p1"},
                 orgs=["p1"], role="member",
                 org_info={"owner_id": "u1", "is_personal": True})
    res = HP.can_repair_hosting({"id": "u1"}, "gitcode:o/r")
    assert res["allowed"] is True
    assert res["reason_code"] == "PERSONAL_ORG_OWNER"


def test_can_repair_hosting_deny_matrix(monkeypatch):
    _setup_owner(monkeypatch, row={"host_user_id": "u2", "org_id": "org1"},
                 orgs=["org1"], role="admin",
                 probe={"state": "deny", "reason": "not_repo_admin"})
    res = HP.can_repair_hosting({"id": "u1"}, "gitcode:o/r")
    assert res["allowed"] is False and res["reason_code"] == "REPO_ADMIN_REQUIRED"

    _setup_owner(monkeypatch, row={"host_user_id": "", "org_id": "p1"},
                 orgs=["p1"], role="member",
                 org_info={"owner_id": "u2", "is_personal": True},
                 probe={"state": "pass", "role": "admin"})
    res = HP.can_repair_hosting({"id": "u1"}, "gitcode:o/r")
    assert res["allowed"] is False

    _setup_owner(monkeypatch, row={"host_user_id": "u9", "org_id": "org1"},
                 orgs=["org1"], role="member",
                 probe={"state": "pass", "role": "admin"})
    res = HP.can_repair_hosting({"id": "u1"}, "gitcode:o/r")
    assert res["allowed"] is False

    _setup_owner(monkeypatch, row={"host_user_id": "", "org_id": ""},
                 probe={"state": "pass", "role": "admin"})
    res = HP.can_repair_hosting({"id": "u1"}, "gitcode:o/r")
    assert res["allowed"] is False
    assert res["reason_code"] == "REPO_UNOWNED_REQUIRES_CLAIM"
    assert res["required_action"] == "claim"
    claim = HP.can_claim_orphan_hosting({"id": "u1"}, "gitcode:o/r")
    assert claim["allowed"] is True


def test_can_repair_hosting_prerequisites_and_upstream_errors(monkeypatch):
    _setup_owner(monkeypatch, row={"host_user_id": "u1", "org_id": ""}, token="")
    res = HP.can_repair_hosting({"id": "u1"}, "gitcode:o/r")
    assert res["allowed"] is False and res["reason_code"] == "TOKEN_NOT_BOUND"

    _setup_owner(monkeypatch, row={"host_user_id": "u1", "org_id": ""})
    res = HP.can_repair_hosting(
        {"id": "u1", "auth_type": "session_token"}, "gitcode:o/r")
    assert res["allowed"] is False and res["reason_code"] == "CAPABILITY_REQUIRED"

    _setup_owner(monkeypatch, row={"host_user_id": "u2", "org_id": "org1"},
                 orgs=["org1"], role="admin",
                 probe={"state": "unknown", "reason": "rate_limited"})
    res = HP.can_repair_hosting({"id": "u1"}, "gitcode:o/r")
    assert res["allowed"] is False and res["retryable"] is True
    assert res["reason_code"] == "UPSTREAM_RATE_LIMITED"


def test_upstream_repo_admin_provider_thresholds(monkeypatch):
    from src.domains.mgmt.vcs.gitcode import GitCodeProvider
    from src.domains.mgmt.vcs.github import GitHubProvider
    from src.domains.mgmt.vcs.gitlab import GitLabProvider
    from src.domains.mgmt.vcs.gitee import GiteeProvider
    from src.domains.mgmt.user import repo_manager as rm

    gitcode_cases = [
        ({"status": 200, "data": {"access_level": 40, "role": "maintainer"}}, "allowed"),
        ({"status": 200, "data": {"access_level": 30}}, "denied"),
    ]
    for res, expect in gitcode_cases:
        monkeypatch.setattr(rm, "get_member_permission_status",
                            lambda *a, r=res, **k: r)
        obj = object.__new__(GitCodeProvider)
        out = obj.is_upstream_repo_admin("tok", "o", "r", "u")
        assert out["state"] == expect, (GitCodeProvider.__name__, res, out)

    for data, expect in [
        ({"access_level": 40, "permission": "admin"}, "allowed"),
        ({"access_level": 30}, "denied"),
    ]:
        obj = object.__new__(GitLabProvider)
        monkeypatch.setattr(obj, "get_collaborator_permission",
                            lambda *a, d=data: d)
        out = obj.is_upstream_repo_admin("tok", "o", "r", "u")
        assert out["state"] == expect, (GitLabProvider.__name__, data, out)

    for res, expect in [
        ({"status": 200, "role": "admin"}, "allowed"),
        ({"status": 200, "role": "owner"}, "allowed"),
        ({"status": 200, "role": "maintain"}, "denied"),
        ({"status": 200, "role": "write"}, "denied"),
    ]:
        monkeypatch.setattr(rm, "get_github_collaborator_permission_status",
                            lambda *a, r=res, **k: r)
        obj = object.__new__(GitHubProvider)
        out = obj.is_upstream_repo_admin("tok", "o", "r", "u")
        assert out["state"] == expect, (GitHubProvider.__name__, res, out)

    for data, expect in [
        ({"role": "admin", "access_level": 50}, "allowed"),
        ({"role": "developer", "access_level": 30}, "denied"),
    ]:
        obj = object.__new__(GiteeProvider)
        monkeypatch.setattr(obj, "get_collaborator_permission",
                            lambda *a, d=data: d)
        out = obj.is_upstream_repo_admin("tok", "o", "r", "u")
        assert out["state"] == expect, (GiteeProvider.__name__, data, out)


def test_upstream_admin_probe_status_classification(monkeypatch):
    from src.domains.mgmt.vcs.gitcode import GitCodeProvider
    from src.domains.mgmt.user import repo_manager as rm

    class _Err(RuntimeError):
        def __init__(self, code):
            super().__init__(f"upstream failed ({code})")
            self.status_code = code

    for code, expect_state, expect_reason in [
        (401, "denied", "credential_rejected"),
        (403, "denied", "upstream_denied"),
        (404, "denied", "upstream_denied"),
        (429, "unknown", "rate_limited"),
        (500, "unknown", "upstream_error"),
    ]:
        monkeypatch.setattr(rm, "get_member_permission_status",
                            lambda *a, c=code, **k: {"status": c, "data": None})
        obj = object.__new__(GitCodeProvider)
        out = obj.is_upstream_repo_admin("tok", "o", "r", "u")
        assert out["state"] == expect_state, (code, out)
        assert out["reason"] == expect_reason, (code, out)

    monkeypatch.setattr(rm, "get_member_permission_status",
                        lambda *a, **k: (_ for _ in ()).throw(_Err(403)))
    obj = object.__new__(GitCodeProvider)
    out = obj.is_upstream_repo_admin("tok", "o", "r", "u")
    assert out["state"] == "denied" and out["upstream_status"] == 403


def test_webhook_alignment_cooldown_and_cross_org_keys():
    from src.domains.mgmt.user import webhook_alignment as align
    assert align.webhook_align_lease_key("gitcode:o/r").startswith("webhook_align:lease:")
    assert align.webhook_align_cooldown_key("gitcode:o/r").startswith("webhook_align:cooldown:")
    assert align.webhook_align_lease_key("gitcode:o/r") != align.webhook_align_cooldown_key("gitcode:o/r")


def test_dry_run_classification():
    from scripts.issue_8322_hosting_dry_run import classify_rows
    accounts = {"u1": {"username": "o", "nickname": "Owner One"}}
    report = classify_rows([
        {"repo_key": "gitcode:o/a", "org_id": "p1", "host_user_id": "",
         "host_status": "", "webhook_id": 1, "owner_id": "u1",
         "is_personal": True, "repo_owner": "o"},
        {"repo_key": "gitcode:o/b", "org_id": "", "host_user_id": "",
         "host_status": "", "webhook_id": 1, "repo_owner": "o"},
        {"repo_key": "gitcode:o/c", "org_id": "o1", "host_user_id": "u2",
         "host_status": "admin_required", "webhook_id": 1,
         "webhook_secret": "sec", "owner_id": "u1", "is_personal": True,
         "repo_owner": "o"},
        {"repo_key": "gitcode:o/d", "org_id": "", "host_user_id": "",
         "host_status": "", "webhook_id": 0, "repo_owner": "Owner One"},
    ], accounts=accounts)
    assert report["summary"]["personal_org_backfill_candidate"] == 1
    assert report["summary"]["unowned_orphan"] == 2
    assert report["summary"]["admin_required_review"] == 1
    assert report["summary"]["backfill_candidate_total"] == 1
    assert report["summary"]["unowned_mapping"] == {
        "username_match_manual_verify": 1,
        "nickname_match_manual_verify": 1,
    }
    admin = [i for i in report["items"] if i["category"] == "admin_required_review"][0]
    assert admin["reclassify"]["proposed_status"] == "pending_upstream_probe"
    assert admin["reclassify"]["webhook_ok"] is True
    assert report["sql"]["snapshot"] and report["collected_at"]
    assert report["proposed_updates"][0]["sql"][0].startswith("UPDATE managed_repos SET host_user_id=")
    assert report["rollback"]["sql"][0].startswith("UPDATE managed_repos SET host_user_id=")


def test_dry_run_evidence_candidate_and_export(tmp_path):
    from scripts.issue_8322_hosting_dry_run import classify_rows, _write_export
    accounts = {"u9": {"username": "proven", "nickname": ""}}
    report = classify_rows([
        {"repo_key": "gitcode:o/u", "org_id": "", "host_user_id": "",
         "host_status": "", "webhook_id": 1, "repo_owner": "x"},
    ], accounts=accounts,
       evidence={"gitcode:o/u": {"account_id": "u9",
                                 "evidence": "4.5 upstream admin proof"}})
    assert report["summary"]["evidence_backfill_candidate"] == 1
    item = report["items"][0]
    assert item["proposed_update"] == {"host_user_id": "u9"}
    assert item["evidence"]["note"] == "4.5 upstream admin proof"
    _write_export(report, str(tmp_path))
    for name in ("report.json", "snapshot_before.json", "apply.sql", "rollback.sql"):
        assert (tmp_path / name).exists()
    assert "UPDATE managed_repos SET host_user_id='u9'" in (tmp_path / "apply.sql").read_text()


def test_backfill_apply_conditional_batches_and_rollback(tmp_path):
    import sqlite3
    from scripts.issue_8322_host_backfill_apply import apply_plan
    db_path = str(tmp_path / "mr.db")
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE managed_repos (repo_key TEXT PRIMARY KEY, "
                 "host_user_id TEXT DEFAULT '', host_status TEXT DEFAULT '', "
                 "host_step TEXT DEFAULT '', host_error TEXT DEFAULT '', "
                 "host_updated_at TEXT DEFAULT '')")
    conn.execute("INSERT INTO managed_repos (repo_key, host_user_id, host_status, "
                 "host_updated_at) VALUES ('gitcode:o/a','','admin_required','t0')")
    conn.execute("INSERT INTO managed_repos (repo_key, host_user_id, host_status, "
                 "host_updated_at) VALUES ('gitcode:o/b','u7','','t0')")
    conn.commit()
    report = {"items": [
        {"repo_key": "gitcode:o/a", "proposed_update": {"host_user_id": "u1"}},
        {"repo_key": "gitcode:o/b", "proposed_update": {"host_user_id": "u2"}},
        {"repo_key": "gitcode:o/missing", "proposed_update": {"host_user_id": "u3"}},
    ]}
    dry = apply_plan(None, report, batch_size=1, apply=False)
    assert dry["planned"] == 3 and dry["applied"] == 0
    rb = str(tmp_path / "rollback_applied.sql")
    res = apply_plan(conn, report, batch_size=1, apply=True, rollback_path=rb)
    assert res["applied"] == 1
    assert {c["reason"] for c in res["conflicts"]} == {
        "already_hosted", "repo_not_found"}
    row = conn.execute("SELECT host_user_id, host_status, host_updated_at "
                       "FROM managed_repos WHERE repo_key='gitcode:o/a'").fetchone()
    assert row == ("u1", "admin_required", "t0")
    row_b = conn.execute("SELECT host_user_id FROM managed_repos "
                         "WHERE repo_key='gitcode:o/b'").fetchone()
    assert row_b == ("u7",)
    assert "SET host_user_id=''" in open(rb, encoding="utf-8").read()
    conn.close()


def test_dry_run_lookup_errors_and_probe_reason_mapping(monkeypatch):
    from scripts.issue_8322_hosting_dry_run import classify_rows, _build_probe
    import src.domains.mgmt.user.hosting_permission as O
    report = classify_rows([
        {"repo_key": "gitcode:o/u", "org_id": "", "host_user_id": "",
         "host_status": "", "webhook_id": 1, "repo_owner": "x"},
    ], lookup_errors=[{"query": "accounts", "error": "db down"}])
    assert report["degraded"] is True
    assert report["lookup_errors"][0]["query"] == "accounts"
    assert report["items"][0]["unowned_mapping"]["lookup_degraded"] is True

    monkeypatch.setattr(
        O, "can_repair_hosting",
        lambda user, repo_key: {"allowed": False,
                                "reason_code": "REPO_ADMIN_REQUIRED"})
    probe = _build_probe({"u1": {"username": "x", "nickname": ""}})
    res = probe("gitcode:o/r", {"effective_owner_id": "u1"})
    assert res["state"] == "deny"
    assert res["reason_code"] == "REPO_ADMIN_REQUIRED"
    monkeypatch.setattr(
        O, "can_repair_hosting",
        lambda user, repo_key: {"allowed": True,
                                "reason_code": "HOST_SELF"})
    probe2 = _build_probe({"u1": {"username": "x", "nickname": ""}})
    assert probe2("gitcode:o/r", {"effective_owner_id": "u1"})["state"] == "pass"


def test_can_host_contract_fallback_and_provider_roles(monkeypatch):
    from datetime import datetime, timezone
    from src.domains.mgmt.routes import repos as R

    fresh = datetime.now(timezone.utc).isoformat()

    def _run(repos, snapshots, uid=1):
        monkeypatch.setattr(R, "_repo_vcs_snapshots", lambda _uid: snapshots)
        monkeypatch.setattr("src.domains.mgmt.user.db.get_user_repo_favorites",
                            lambda _uid: {})
        return R._filter_repos(uid, repos)

    repo_admin = {"repo_key": "gitcode:o/r", "full_name": "o/r",
                  "owner": "o", "name": "r", "is_admin": True}
    # can_host 保持既有契约（= is_admin）；角色派生能力另放 can_host_by_role。
    out = _run([repo_admin], {})
    assert out[0]["can_host"] is True
    assert out[0]["can_host_by_role"] is True
    assert out[0]["is_repo_admin"] is True
    assert out[0]["role"] == "Admin"

    out = _run([{**repo_admin, "is_admin": False}],
               {"gitcode:o/r": ("admin", "ok", fresh)})
    assert out[0]["can_host"] is False
    assert out[0]["can_host_by_role"] is True and out[0]["is_repo_admin"] is True
    assert out[0]["role"] == "Member"

    out = _run([{**repo_admin, "is_admin": False}],
               {"gitcode:o/r": ("maintainer", "ok", fresh)})
    assert out[0]["can_host"] is False
    assert out[0]["can_host_by_role"] is True and out[0]["is_repo_admin"] is True

    out = _run([{"repo_key": "github:o/r", "full_name": "o/r",
                 "owner": "o", "name": "r", "is_admin": False}],
               {"github:o/r": ("maintain", "ok", fresh)})
    assert out[0]["can_host"] is False and out[0]["can_host_by_role"] is False
    assert out[0]["is_repo_admin"] is False

    out = _run([repo_admin], {"gitcode:o/r": ("admin", "denied", fresh)})
    assert out[0]["can_host"] is True and out[0]["can_host_by_role"] is False
    assert out[0]["is_repo_admin"] is False
    out = _run([repo_admin], {"gitcode:o/r": ("admin", "unknown", fresh)})
    assert out[0]["can_host"] is True and out[0]["can_host_by_role"] is False
    assert out[0]["is_repo_admin"] is False
    # Issue #8322 第 144 行：快照过期/缺失时间戳时不得放行。
    out = _run([{**repo_admin, "is_admin": False}],
               {"gitcode:o/r": ("admin", "ok", "2020-01-01T00:00:00Z")})
    assert out[0]["can_host_by_role"] is False and out[0]["is_repo_admin"] is False
    out = _run([{**repo_admin, "is_admin": False}],
               {"gitcode:o/r": ("admin", "ok", "")})
    assert out[0]["can_host_by_role"] is False and out[0]["is_repo_admin"] is False
    out = _run([{**repo_admin, "is_admin": False}],
               {"gitcode:o/r": ("maintainer", "ok", "2020-01-01T00:00:00Z")})
    assert out[0]["can_host_by_role"] is False and out[0]["is_repo_admin"] is False


def test_dry_run_review_backfill_separated_and_invalid_evidence_recorded():
    from scripts.issue_8322_hosting_dry_run import classify_rows
    accounts = {"u1": {"username": "o", "nickname": ""}}
    report = classify_rows([
        {"repo_key": "gitcode:o/rev", "org_id": "p1", "host_user_id": "",
         "host_status": "admin_required", "webhook_id": 1,
         "webhook_secret": "sec", "owner_id": "u1", "is_personal": True,
         "repo_owner": "o"},
        {"repo_key": "gitcode:o/ev", "org_id": "", "host_user_id": "",
         "host_status": "", "webhook_id": 1, "repo_owner": "x"},
        {"repo_key": "gitcode:o/null", "org_id": "", "host_user_id": "",
         "host_status": "", "webhook_id": 1, "repo_owner": "x"},
    ], accounts=accounts, evidence={
        "gitcode:o/ev": {"account_id": "nobody"},
        "gitcode:o/null": None,
    })
    rev = [i for i in report["items"] if i["repo_key"] == "gitcode:o/rev"][0]
    assert rev["category"] == "admin_required_review"
    assert "proposed_update" not in rev
    assert rev["review_backfill_update"] == {"host_user_id": "u1"}
    assert report["proposed_updates"] == []
    assert report["review_backfill_updates"] == [
        {"repo_key": "gitcode:o/rev", "set": {"host_user_id": "u1"}}]
    assert report["rejected_evidence"] == [
        {"repo_key": "gitcode:o/ev", "account_id": "nobody",
         "reason": "unknown_account"},
        {"repo_key": "gitcode:o/null", "account_id": "",
         "reason": "null_evidence"},
    ]
    assert report["summary"]["rejected_evidence_total"] == 2
    assert report["summary"]["review_backfill_update_total"] == 1


def test_backfill_apply_rolls_back_and_closes_cursor_on_error(tmp_path):
    import sqlite3
    from scripts.issue_8322_host_backfill_apply import apply_plan
    db_path = str(tmp_path / "mr.db")
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE managed_repos (repo_key TEXT PRIMARY KEY, "
                 "host_user_id TEXT DEFAULT '')")
    conn.execute("INSERT INTO managed_repos (repo_key, host_user_id) "
                 "VALUES ('gitcode:o/a','')")
    conn.execute("INSERT INTO managed_repos (repo_key, host_user_id) "
                 "VALUES ('gitcode:o/b','')")
    conn.execute("CREATE TRIGGER fail_b BEFORE UPDATE ON managed_repos "
                 "WHEN NEW.repo_key='gitcode:o/b' "
                 "BEGIN SELECT RAISE(ABORT,'boom'); END")
    conn.commit()
    cursors = []
    class _Conn:
        def cursor(self):
            cur = conn.cursor(); cursors.append(cur); return cur
        def commit(self):
            return conn.commit()
        def rollback(self):
            return conn.rollback()
    report = {"items": [
        {"repo_key": "gitcode:o/a", "proposed_update": {"host_user_id": "u1"}},
        {"repo_key": "gitcode:o/b", "proposed_update": {"host_user_id": "u2"}},
    ]}
    with pytest.raises(sqlite3.IntegrityError):
        apply_plan(_Conn(), report, batch_size=2, apply=True)
    rows = dict(conn.execute("SELECT repo_key, host_user_id FROM managed_repos"))
    assert rows == {"gitcode:o/a": "", "gitcode:o/b": ""}
    with pytest.raises(sqlite3.ProgrammingError):
        cursors[0].execute("SELECT 1")
    conn.close()


def test_gitlab_precheck_uses_unified_provider_port(monkeypatch):
    from fastapi import HTTPException
    import src.domains.mgmt.vcs as vcs_mod
    from src.domains.mgmt.routes import repos as R
    calls = []

    class _Prov:
        def verify_token(self, token):
            return {"username": "bob"}

        def is_upstream_repo_admin(self, token, owner, repo, login):
            calls.append((token, owner, repo, login))
            return {"state": "denied", "reason": "not_repo_admin"}

    monkeypatch.setattr(vcs_mod, "create_provider", lambda p: _Prov())
    with pytest.raises(HTTPException) as ei:
        R._gitlab_host_precheck("gitlab", "o", "r", "tok")
    assert ei.value.status_code == 403
    assert ei.value.detail.get("message") == "无权限托管该仓库：需要仓库管理员权限"
    assert calls == [("tok", "o", "r", "bob")]

    class _Allow(_Prov):
        def is_upstream_repo_admin(self, token, owner, repo, login):
            calls.append((token, owner, repo, login))
            return {"state": "allowed"}

    monkeypatch.setattr(vcs_mod, "create_provider", lambda p: _Allow())
    R._gitlab_host_precheck("gitlab", "o", "r", "tok")
    assert len(calls) == 2


def test_v5_precheck_provider_factory_error_not_swallowed(monkeypatch):
    from fastapi import HTTPException
    import src.domains.mgmt.vcs as vcs_mod
    import src.domains.mgmt.user.repo_manager as RM
    from src.domains.mgmt.routes import repos as R
    monkeypatch.setattr(R, "with_oauth_token", lambda user, provider, cb: cb("tok"))
    monkeypatch.setattr(RM, "_req", lambda m, u, t: {"login": "bob"})

    def _boom(p):
        raise RuntimeError("factory down")

    monkeypatch.setattr(vcs_mod, "create_provider", _boom)
    with pytest.raises(HTTPException) as ei:
        R._v5_host_precheck("gitcode", "o", "r", "tok",
                            {"id": "1", "username": "bob"})
    assert ei.value.status_code == 502
    assert ei.value.detail.get("error_code") == "HOST_PERMISSION_CHECK_FAILED"


def test_v5_precheck_uses_unified_provider_port(monkeypatch):
    from fastapi import HTTPException
    import src.domains.mgmt.vcs as vcs_mod
    import src.domains.mgmt.user.repo_manager as RM
    from src.domains.mgmt.routes import repos as R
    calls = []

    class _Prov:
        def is_upstream_repo_admin(self, token, owner, repo, login):
            calls.append((token, owner, repo, login))
            return {"state": "denied"}

    monkeypatch.setattr(R, "with_oauth_token", lambda user, provider, cb: cb("tok"))
    monkeypatch.setattr(RM, "_req", lambda method, url, token: {"login": "bob"})
    monkeypatch.setattr(vcs_mod, "create_provider", lambda p: _Prov())
    with pytest.raises(HTTPException) as ei:
        R._v5_host_precheck("gitcode", "o", "r", "tok", {"id": 1})
    assert ei.value.status_code == 403
    assert calls == [("tok", "o", "r", "bob")]


class _RecordingCursor:
    def __init__(self, owner):
        self._owner = owner
        self._cur = None
        self._lock_row = None

    def _delegate(self):
        if self._cur is None:
            self._cur = self._owner._conn.cursor()
        return self._cur

    def execute(self, sql, params=None):
        if "GET_LOCK" in sql:
            self._owner.queries.append(("GET_LOCK", sql))
            self._lock_row = (1,)
            return self
        if "RELEASE_LOCK" in sql:
            self._owner.queries.append(("RELEASE_LOCK", sql))
            self._lock_row = (1,)
            return self
        self._owner.queries.append(("SQL", sql))
        cur = self._delegate()
        return cur.execute(sql, params) if params is not None else cur.execute(sql)

    def fetchone(self):
        if self._lock_row is not None:
            row, self._lock_row = self._lock_row, None
            return row
        return self._delegate().fetchone()

    def fetchall(self):
        return self._delegate().fetchall()

    @property
    def description(self):
        return self._delegate().description

    def close(self):
        if self._cur is not None:
            self._cur.close()


class _RecordingConn:
    def __init__(self, conn):
        self._conn = conn
        self.queries = []

    def cursor(self):
        return _RecordingCursor(self)

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        return self._conn.rollback()


def _mysql_backend_env(monkeypatch, value):
    monkeypatch.delenv("DEVOPS_DB_BACKEND", raising=False)
    monkeypatch.delenv("GRAPE_DB_BACKEND", raising=False)
    monkeypatch.setenv("DEVOPS_DB_BACKEND", value)
    from src.kernel import mysql_compat
    monkeypatch.setitem(mysql_compat._DB_BACKEND_CACHE, "entry", None)


def test_audit_serial_dialect_uses_backend_sources(monkeypatch, tmp_path):
    import sqlite3
    from src.domains.mgmt.audit.serial import audit_dialect, acquire_audit_serial
    from src.domains.mgmt.audit.store import AuditStore, ensure_schema
    from src.kernel.audit.model import AuditEvent
    from src.kernel import mysql_compat

    cfg_path = tmp_path / "db-backend.json"
    cfg_path.write_text('{"backend": "mysql", "mysql": {}}', encoding="utf-8")
    monkeypatch.delenv("DEVOPS_DB_BACKEND", raising=False)
    monkeypatch.delenv("GRAPE_DB_BACKEND", raising=False)
    monkeypatch.setattr(mysql_compat, "_DB_BACKEND_CONFIG_PATH", str(cfg_path))
    monkeypatch.setitem(mysql_compat._DB_BACKEND_CACHE, "entry", None)
    assert audit_dialect() == "mysql"

    conn = sqlite3.connect(":memory:")
    ensure_schema(conn, "sqlite")
    wrapped = _RecordingConn(conn)
    assert audit_dialect(wrapped) == "mysql"
    store = AuditStore(wrapped, dialect=None)
    store.write(AuditEvent(event_type="login_success", route="/api/x",
                           method="POST", domain="mgmt", event_uid="u1"))
    assert any(k == "GET_LOCK" for k, _ in wrapped.queries)
    assert not any("BEGIN IMMEDIATE" in sql.upper() for _, sql in wrapped.queries)
    assert conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0] == 1

    for value in ("rds", "1", "true"):
        _mysql_backend_env(monkeypatch, value)
        assert audit_dialect() == "mysql"
        wrapped2 = _RecordingConn(sqlite3.connect(":memory:"))
        assert acquire_audit_serial(wrapped2) == "mysql"
        assert any(k == "GET_LOCK" for k, _ in wrapped2.queries)
        assert not any("BEGIN IMMEDIATE" in sql.upper() for _, sql in wrapped2.queries)


def test_log_audit_rehost_event_persists_with_old_new_host(monkeypatch):
    import json
    import sqlite3
    import threading

    from src.api import audit_boot
    from src.domains.mgmt.auth import audit as auth_audit

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE audit_logs (seq INTEGER PRIMARY KEY, event_type TEXT, "
        "user_id TEXT, operator_id TEXT, ip TEXT, detail TEXT, prev_hash TEXT, "
        "curr_hash TEXT, created_at TEXT)")
    wrapped = _RecordingConn(conn)
    _mysql_backend_env(monkeypatch, "rds")
    monkeypatch.setattr(auth_audit, "db", wrapped)
    monkeypatch.setattr(auth_audit, "db_lock", threading.RLock())
    monkeypatch.setattr(audit_boot, "audit_enabled", lambda: False)

    auth_audit.log_audit("repos_rehost_self", user_id="u1", operator_id="u1",
                         detail={"repo_key": "github:o/r",
                                 "old_host_user_id": "old-host",
                                 "new_host_user_id": "u1"})
    row = conn.execute("SELECT event_type, detail FROM audit_logs").fetchone()
    assert row[0] == "repos_rehost_self"
    detail = json.loads(row[1])
    assert detail["old_host_user_id"] == "old-host"
    assert detail["new_host_user_id"] == "u1"
    assert any(k == "GET_LOCK" for k, _ in wrapped.queries)
    assert not any("BEGIN IMMEDIATE" in sql.upper() for _, sql in wrapped.queries)
    assert "repos_rehost_self" in auth_audit.EVENT_TYPES


def _patch_unified_route_env(monkeypatch, *, probe=None, token="tok"):
    import src.domains.mgmt.user.db as mgmt_db
    from src.domains.mgmt.routes import repos as R
    from src.domains.mgmt.user import repo_ownership as O

    monkeypatch.setattr(R, "_resolve_repo_action_key", lambda *a, **k: "gitcode:o/r")
    monkeypatch.setattr("src.domains.mgmt.repo_key_resolve.resolve_repo_key",
                        lambda full, provider="": ("gitcode:o/r", []))
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr("src.api.deps.check_repo_write_access", lambda *a, **k: None)
    monkeypatch.setattr(mgmt_db, "managed_repo_exists", lambda rk: True)
    monkeypatch.setattr(mgmt_db, "get_managed_repo_owner_row_strict",
                        lambda rk: {"host_user_id": "old-host", "org_id": "org1"})
    monkeypatch.setattr(mgmt_db, "resolve_managed_repo_key",
                        lambda o, r, **k: "gitcode:o/r")
    monkeypatch.setattr("src.domains.mgmt.user.org_db.get_org_ids_by_repo_key",
                        lambda rk, **_k: ["org1"])
    monkeypatch.setattr("src.domains.mgmt.user.org_db.get_member_role",
                        lambda uid, oid: "admin")
    monkeypatch.setattr("src.domains.mgmt.user.org_db.get_org_owner_info",
                        lambda oid: {"id": oid, "owner_id": "", "is_personal": False})
    monkeypatch.setattr(R, "get_user_token_for", lambda *a, **k: token)
    monkeypatch.setattr(HR, "get_user_token_for", lambda *a, **k: token)
    monkeypatch.setattr(R, "_host_status_marker",
                        lambda *a, **k: (lambda *x, **y: None))
    monkeypatch.setattr(HP, "get_user_token_for", lambda *a, **k: token)
    monkeypatch.setattr(HP, "_probe_upstream_repo_admin",
                        lambda *a, **k: probe or {"state": "deny",
                                                  "reason": "upstream_denied",
                                                  "upstream_status": 403})
    return R, mgmt_db, O


def test_three_entry_permission_reason_parity(monkeypatch):
    from fastapi import HTTPException

    R, _mgmt_db, _O = _patch_unified_route_env(monkeypatch)
    user = {"id": "u1", "username": "u1", "auth_type": "jwt"}
    for call in (
        lambda: R.repair_host("o", "r", provider="gitcode", user=user),
        lambda: R.rebuild_repo_webhook_action("o", "r", provider="gitcode",
                                              repo_key="", user=user),
        lambda: R.rehost_repo_with_current_user("o", "r", provider="gitcode",
                                                repo_key="", user=user),
    ):
        with pytest.raises(HTTPException) as ei:
            call()
        assert ei.value.status_code == 403
        assert ei.value.detail["error_code"] == "REPO_ADMIN_REQUIRED"


def test_three_entry_missing_token_returns_400(monkeypatch):
    from fastapi import HTTPException

    R, _mgmt_db, _O = _patch_unified_route_env(monkeypatch, token="")
    user = {"id": "u1", "username": "u1", "auth_type": "jwt"}
    for call in (
        lambda: R.repair_host("o", "r", provider="gitcode", user=user),
        lambda: R.rebuild_repo_webhook_action("o", "r", provider="gitcode",
                                              repo_key="", user=user),
        lambda: R.rehost_repo_with_current_user("o", "r", provider="gitcode",
                                                repo_key="", user=user),
    ):
        with pytest.raises(HTTPException) as ei:
            call()
        assert ei.value.status_code == 400
        assert ei.value.detail["error_code"] == "TOKEN_NOT_BOUND"


def test_rehost_swaps_host_with_cas_and_audits_old_new(monkeypatch):
    from src.domains.mgmt.auth.audit import EVENT_TYPES
    from src.domains.mgmt.routes import repos as R
    from src.domains.mgmt.user import webhook_alignment as align

    _R, mgmt_db, _O = _patch_unified_route_env(
        monkeypatch, probe={"state": "pass", "role": "admin"})
    cas_calls = []
    audits = []

    class _Prov:
        def verify_token(self, token):
            return {"login": "u1"}

    monkeypatch.setattr("src.domains.mgmt.vcs.create_provider", lambda p: _Prov())
    monkeypatch.setattr(mgmt_db, "update_managed_repo_host_user_cas",
                        lambda rk, uid, old: (cas_calls.append((rk, uid, old)),
                                              "updated")[-1])
    monkeypatch.setattr("src.domains.mgmt.public.set_credential_health_any",
                        lambda *a, **k: None)
    monkeypatch.setattr(mgmt_db, "set_host_status_for_host_credential",
                        lambda *a, **k: None)
    monkeypatch.setattr(mgmt_db, "reconcile_credential_host_status",
                        lambda rk: {"complete": True, "missing": []})
    monkeypatch.setattr(mgmt_db, "get_host_status", lambda rk: "")
    monkeypatch.setattr(align, "rebuild_managed_webhook", lambda *a, **k: {})
    monkeypatch.setattr(R, "log_audit",
                        lambda event, **kw: audits.append((event, kw)))

    user = {"id": "u1", "username": "u1", "auth_type": "jwt"}
    out = R.rehost_repo_with_current_user(
        "o", "r", provider="gitcode", repo_key="", user=user)
    assert out["repo_key"] == "gitcode:o/r"
    assert cas_calls == [("gitcode:o/r", "u1", "old-host")]
    rehost_audits = [a for a in audits if a[0] == "repos_rehost_self"]
    assert rehost_audits
    detail = rehost_audits[-1][1]["detail"]
    assert detail["old_host_user_id"] == "old-host"
    assert detail["new_host_user_id"] == "u1"
    assert detail["authorization"] == "ORG_ADMIN_AND_UPSTREAM_ADMIN"
    assert "repos_rehost_self" in EVENT_TYPES

    from fastapi import HTTPException
    cas_calls.clear()
    audits.clear()
    monkeypatch.setattr(mgmt_db, "update_managed_repo_host_user_cas",
                        lambda rk, uid, old: "conflict")
    with pytest.raises(HTTPException) as ei:
        R.rehost_repo_with_current_user(
            "o", "r", provider="gitcode", repo_key="", user=user)
    assert ei.value.status_code == 409
    assert ei.value.detail["error_code"] == "REPO_HOST_CONFLICT"
    assert not [a for a in audits if a[0] == "repos_rehost_self"]


def test_align_one_terminal_touch_false_and_structured_only(monkeypatch):
    import src.domains.mgmt.user.db as mgmt_db
    import src.domains.mgmt.user.repo_manager as rm_mod
    from src.domains.mgmt.user import webhook_alignment as align

    status_calls, diag_calls = [], []
    monkeypatch.setattr(mgmt_db, "set_host_status",
                        lambda *a, **kw: status_calls.append((a, kw)))
    monkeypatch.setattr(mgmt_db, "update_host_diagnostics",
                        lambda *a, **kw: diag_calls.append((a, kw)))
    monkeypatch.setattr(mgmt_db, "get_host_user_id", lambda rk: "u1")
    monkeypatch.setattr(mgmt_db, "_rebuild_webhook_url_for_provider",
                        lambda url, provider: url + "/webhook/" + provider)
    monkeypatch.setattr(mgmt_db, "clear_managed_webhook_state", lambda rk: True)

    def _raise_403(*a, **k):
        err = RuntimeError("forbidden")
        err.status_code = 403
        raise err

    monkeypatch.setattr(rm_mod, "build_repo_webhook_with_candidates", _raise_403)
    row = {"repo_key": "gitcode:o/r", "provider": "gitcode", "owner": "o",
           "repo": "r", "hook_id": 1, "cfg": {"webhook_dialect": "v5"},
           "host_user_id": "u1", "org_id": ""}
    out = align._align_one(row, "https://x", lambda rk: [("global_bot", "tok")])
    assert out["action"] == align.ADMIN_REQUIRED_STATUS
    assert status_calls and status_calls[-1][1].get("touch") is False
    assert diag_calls == []

    status_calls.clear()
    diag_calls.clear()

    def _raise_text_only(*a, **k):
        raise RuntimeError("upstream note mentions 403 but has no status")

    monkeypatch.setattr(rm_mod, "build_repo_webhook_with_candidates", _raise_text_only)
    out = align._align_one(row, "https://x", lambda rk: [("global_bot", "tok")])
    assert out["action"] == align.PENDING_STATUS
    assert status_calls == []
    assert diag_calls and diag_calls[-1][0][0] == "gitcode:o/r"


def test_set_host_status_touch_false_keeps_updated_at(monkeypatch):
    from src.kernel.session_manager import db, db_lock
    from src.domains.mgmt.user import db as user_db

    rk = "gitcode:o/touch8322"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
        db.commit()
    user_db.add_managed_repo(rk, "o", "touch8322", webhook_id=1)
    try:
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE managed_repos SET host_updated_at='2000-01-01 00:00:00' "
                      "WHERE repo_key=?", (rk,))
            db.commit()
        user_db.set_host_status(rk, "admin_required", "step", "err", touch=False)
        with db_lock:
            c = db.cursor()
            c.execute("SELECT host_updated_at FROM managed_repos WHERE repo_key=?", (rk,))
            assert c.fetchone()[0] == "2000-01-01 00:00:00"
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            db.commit()


def test_owner_mode_rows_batches_org_prefetch_and_filters(monkeypatch):
    import src.domains.mgmt.user.repo_manager as rm_mod
    from src.domains.mgmt.user import org_db, webhook_alignment as align

    raw_rows = [
        ("github:o/unowned", 0, "webhook_pending", "", ""),
        ("github:o/owned", 0, "webhook_pending", "u1", "org1"),
        ("github:o/cross", 100, "", "u2", "org1"),
    ]
    monkeypatch.setattr(HA, "_paged_scan", lambda *a, **k: raw_rows)
    monkeypatch.setattr(rm_mod, "get_hosting_provider_config",
                        lambda p: {"webhook_dialect": "github_web",
                                   "bot_token": "global-bot"})
    calls = {"owner_map": 0, "repo_map": 0}

    def _owner_map(ids):
        calls["owner_map"] += 1
        return {i: {"id": i, "owner_id": "u1", "is_personal": True} for i in ids}

    def _repo_map(keys, **_k):
        calls["repo_map"] += 1
        return {k: (["other-org"] if k.endswith("/cross") else ["org1"])
                for k in keys}

    monkeypatch.setattr(org_db, "get_org_owner_info_map", _owner_map)
    monkeypatch.setattr(org_db, "get_org_ids_by_repo_keys", _repo_map)
    rows = align._owner_mode_rows()
    assert calls == {"owner_map": 1, "repo_map": 1}
    assert [r["repo_key"] for r in rows] == ["github:o/owned"]


def test_align_webhook_secrets_cooldown_and_lease_skip(monkeypatch):
    from src.domains.mgmt.user import org_db, webhook_alignment as align

    monkeypatch.setattr(org_db, "get_org_owner_info", lambda oid: {})
    monkeypatch.setattr(org_db, "get_org_ids_by_repo_key",
                        lambda rk, **_k: [])
    rows = [{"repo_key": "gitcode:o/r", "provider": "gitcode", "owner": "o",
             "repo": "r", "hook_id": 1, "cfg": {},
             "host_user_id": "u1", "org_id": ""}]
    monkeypatch.setattr(align, "_cooldown_active", lambda rk: True)
    out = align.align_webhook_secrets(rows_provider=lambda: rows,
                                      webhook_url="https://x")
    assert out["cooldown"] == 1 and out["skipped"] == 1

    monkeypatch.setattr(align, "_cooldown_active", lambda rk: False)
    monkeypatch.setattr(align, "_acquire_align_lease", lambda rk: False)
    out = align.align_webhook_secrets(rows_provider=lambda: rows,
                                      webhook_url="https://x")
    assert out["lease_busy"] == 1 and out["skipped"] == 1


def test_upstream_admin_cache_prunes_expired_and_caps(monkeypatch):
    from src.domains.mgmt.user import hosting_permission as O

    monkeypatch.setattr(O, "UPSTREAM_ADMIN_CACHE_MAX_ENTRIES", 2)
    HP._UPSTREAM_ADMIN_CACHE.clear()
    HP._UPSTREAM_ADMIN_CACHE.update({
        ("a",): (0.0, {"state": "pass"}),
        ("b",): (90.0, {"state": "pass"}),
        ("c",): (100.0, {"state": "pass"}),
        ("d",): (110.0, {"state": "pass"}),
    })
    HP._prune_upstream_admin_cache_locked(120.0, 60.0)
    assert set(HP._UPSTREAM_ADMIN_CACHE) == {("d",), ("c",)}
    HP.clear_upstream_repo_admin_cache()
    # 默认启用短 TTL 缓存与 single-flight（固定常量）。
    assert HP._upstream_cache_ttl() == 60.0
    assert HP._upstream_singleflight_wait() == 5.0
    assert HP._upstream_cache_enabled() is True
    monkeypatch.setattr(HP, "_probe_upstream_repo_admin_uncached",
                        lambda *a, **k: {"state": "pass", "role": "admin"})


def test_can_repair_maps_provider_failure_classes(monkeypatch):
    _setup_owner(monkeypatch, row={"host_user_id": "u2", "org_id": "org1"},
                 orgs=["org1"], role="admin")
    for probe, reason, retryable in [
        ({"state": "deny", "reason": "credential_rejected", "upstream_status": 401},
         "UPSTREAM_CREDENTIAL_INVALID", False),
        ({"state": "deny", "reason": "upstream_denied", "upstream_status": 404},
         "REPO_ADMIN_REQUIRED", False),
        ({"state": "unknown", "reason": "rate_limited", "upstream_status": 429},
         "UPSTREAM_RATE_LIMITED", True),
        ({"state": "unknown", "reason": "upstream_error", "upstream_status": 503},
         "UPSTREAM_UNAVAILABLE", True),
    ]:
        monkeypatch.setattr(HP, "_probe_upstream_repo_admin", lambda *a, p=probe, **k: p)
        out = HP.can_repair_hosting({"id": "u1"}, "gitcode:o/r")
        assert out["allowed"] is False
        assert out["reason_code"] == reason, (probe, out)
        assert out["retryable"] is retryable


def test_can_repair_orphan_upstream_unknown_is_retryable(monkeypatch):
    for probe, reason, retryable in [
        ({"state": "unknown", "reason": "upstream_unavailable"},
         "UPSTREAM_UNAVAILABLE", True),
        ({"state": "unknown", "reason": "upstream_error"},
         "UPSTREAM_UNAVAILABLE", True),
        ({"state": "unknown", "reason": "rate_limited", "upstream_status": 429},
         "UPSTREAM_RATE_LIMITED", True),
        ({"state": "unknown", "reason": "no_credential"},
         "REPO_CLAIM_FORBIDDEN", False),
    ]:
        _setup_owner(monkeypatch, row={"host_user_id": "", "org_id": ""},
                     orgs=[], role="member", probe=probe)
        out = HP.can_repair_hosting({"id": "u1"}, "gitcode:o/r")
        assert out["allowed"] is False
        assert out["reason_code"] == reason, (probe, out)
        assert out["retryable"] is retryable


def test_audit_body_failure_accounting_helpers():
    from src.kernel.audit.decorators import _body_failure_status

    assert _body_failure_status({"status": "error", "error_code": "X"}) == 502
    assert _body_failure_status({"detail": {"code": 403}}) == 403
    assert _body_failure_status({"status": "ok", "host_status": ""}) == 0

def test_webhook_reconcile_missing_does_not_touch_host_updated_at(monkeypatch):
    from src.domains.mgmt.user import webhook_alignment as align
    from src.domains.mgmt.user import db as mgmt_db

    monkeypatch.setattr(align, "_audit_webhook_event", lambda *a, **k: None)
    monkeypatch.setattr(mgmt_db, "managed_repo_exists", lambda rk: False)
    captured = {}
    monkeypatch.setattr(mgmt_db, "upsert_host_status",
                        lambda *a, **k: captured.update(k))
    align._apply_reconcile_missing("gitcode:o/r", "o", "r", "gitcode", "upstream_gone")
    assert captured.get("touch") is False


def test_can_repair_hosting_org_lookup_failure_is_retryable_not_denied(monkeypatch):
    _setup_owner(monkeypatch, row={"host_user_id": "u2", "org_id": "org1"},
                 orgs=["org1"], role="admin",
                 probe={"state": "pass", "role": "admin"})
    def _boom(rk, **_k):
        raise RuntimeError("org db down")
    monkeypatch.setattr("src.domains.mgmt.user.org_db.get_org_ids_by_repo_key", _boom)
    res = HP.can_repair_hosting({"id": "u1"}, "gitcode:o/r")
    assert res["allowed"] is False
    assert res["reason_code"] == "REPO_OWNERSHIP_CHECK_UNAVAILABLE"
    assert res["retryable"] is True


def test_acquire_align_lease_failure_fails_closed_and_records(monkeypatch):
    from src.domains.mgmt.user import webhook_alignment as align
    recorded = []
    monkeypatch.setattr(align, "_record_outcome",
                        lambda p, o: recorded.append((p, o)))
    import src.kernel.lock as lock
    monkeypatch.setattr(lock, "acquire_lock",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("lock db down")))
    assert align._acquire_align_lease("gitcode:o/r") is False
    assert ("gitcode", "lease_degraded") in recorded
    # 默认租约/冷却常量启用，不依赖外部环境变量。
    assert align._align_lease_ttl() == 300
    assert align._align_cooldown_ttl() == 900


def test_body_failure_status_treats_failed_as_failure():
    from src.kernel.audit.decorators import _body_failure_status

    assert _body_failure_status({"status": "failed"}) >= 400
    assert _body_failure_status({"status": "ok", "status_code": 200}) == 0

def test_repair_preserve_host_user_id_aborts_on_read_failure(monkeypatch):
    from src.domains.mgmt.routes import repos as R
    from fastapi import HTTPException

    monkeypatch.setattr("src.domains.mgmt.user.db.get_managed_repo_owner_row_strict",
                        lambda rk: {"host_user_id": "u-existing"})
    assert R._repair_preserve_host_user_id("gitcode:o/r") == "u-existing"

    def _boom(rk):
        raise RuntimeError("mgmt db down")
    monkeypatch.setattr("src.domains.mgmt.user.db.get_managed_repo_owner_row_strict", _boom)
    with pytest.raises(HTTPException) as ei:
        R._repair_preserve_host_user_id("gitcode:o/r")
    assert ei.value.status_code == 503
    assert ei.value.detail.get("error_code") == "REPO_OWNERSHIP_CHECK_UNAVAILABLE"
    assert ei.value.detail.get("retryable") is True


def test_row_owner_facts_marks_lookup_failed_on_org_owner_error(monkeypatch):
    from src.domains.mgmt.user import org_db, webhook_alignment as align

    def _boom(oid):
        raise RuntimeError("org db down")
    monkeypatch.setattr(org_db, "get_org_owner_info", _boom)
    monkeypatch.setattr(org_db, "get_org_ids_by_repo_key", lambda rk, **_k: ["org1"])
    facts = align._row_owner_facts({"repo_key": "gitcode:o/r", "host_user_id": "",
                                    "org_id": "org1"})
    assert facts["lookup_failed"] is True
    assert facts["owner_known"] is False

def test_ownership_context_org_owner_lookup_failure_marks_retryable(monkeypatch):
    from src.domains.mgmt.user import org_db, repo_ownership as O

    rec = {"ok": True, "row": {"host_user_id": "", "org_id": "org1"},
           "cands": ["org1"], "lookup_failed": False,
           "is_org_admin": False}
    monkeypatch.setattr(O, "_recorded_ownership", lambda uid, rk: dict(rec))

    def _boom(oid, **_k):
        raise RuntimeError("org db down")
    monkeypatch.setattr(org_db, "get_org_owner_info", _boom)
    ctx = HP._ownership_context({"id": "u1"}, "gitcode:o/r")
    assert ctx["lookup_failed"] is True

    monkeypatch.setattr(HP, "_ownership_context", lambda uid, rk: ctx)
    res = HP.can_repair_hosting({"id": "u1", "username": "u1", "auth_type": "jwt"},
                               "gitcode:o/r", api_token="tok")
    assert res["allowed"] is False
    assert res["reason_code"] == "REPO_OWNERSHIP_CHECK_UNAVAILABLE"
    assert res["retryable"] is True


def test_owner_prefetch_failure_keeps_lookup_failed_rows_and_counts_metric(monkeypatch):
    import src.domains.mgmt.user.repo_manager as rm_mod
    from src.domains.mgmt.user import org_db, webhook_alignment as align

    raw_rows = [("github:o/personal", 0, "webhook_pending", "", "org1")]
    monkeypatch.setattr(HA, "_paged_scan", lambda *a, **k: raw_rows)
    monkeypatch.setattr(rm_mod, "get_hosting_provider_config",
                        lambda p: {"webhook_dialect": "github_web",
                                   "bot_token": "global-bot"})
    monkeypatch.setattr(org_db, "get_org_ids_by_repo_keys",
                        lambda keys, **_k: {k: ["org1"] for k in keys})

    def _boom(ids, **_k):
        raise RuntimeError("org db down")
    monkeypatch.setattr(org_db, "get_org_owner_info_map", _boom)
    rows = align._owner_mode_rows()
    assert len(rows) == 1
    assert rows[0]["_owner_facts"]["lookup_failed"] is True

    recorded = []
    monkeypatch.setattr(align, "_record_outcome",
                        lambda p, o: recorded.append((p, o)))
    out = align.align_webhook_secrets(rows_provider=lambda: rows,
                                      webhook_url="https://x")
    assert out["skipped"] == 1
    assert out["items"][0]["skipped_reason"] == "ownership_unknown"
    assert ("github", "skipped_ownership_unknown") in recorded


def test_limit_prefilter_reuses_cooldown_result_without_second_query(monkeypatch):
    from src.domains.mgmt.user import webhook_alignment as align

    rows = [
        {"repo_key": "gitcode:o/cool", "provider": "gitcode", "owner": "o",
         "repo": "cool", "hook_id": 1, "cfg": {},
         "host_user_id": "u1", "org_id": ""},
        {"repo_key": "gitcode:o/warm", "provider": "gitcode", "owner": "o",
         "repo": "warm", "hook_id": 1, "cfg": {},
         "host_user_id": "u1", "org_id": ""},
        {"repo_key": "gitcode:o/later", "provider": "gitcode", "owner": "o",
         "repo": "later", "hook_id": 1, "cfg": {},
         "host_user_id": "u1", "org_id": ""},
    ]
    calls = []

    def _cooldown(rk):
        calls.append(rk)
        return rk.endswith("/cool")
    monkeypatch.setattr(align, "_cooldown_active", _cooldown)
    monkeypatch.setattr(align, "_acquire_align_lease", lambda rk: True)
    monkeypatch.setattr(align, "_renew_align_lease", lambda rk: True)
    monkeypatch.setattr(align, "_release_align_lease", lambda rk: None)
    monkeypatch.setattr(align, "_align_one",
                        lambda row, auth, res: {"repo_key": row["repo_key"],
                                                "action": "aligned",
                                                "provider": row["provider"],
                                                "hook_id": 2, "old_hook_id": 1,
                                                "token_source": "bot"})
    monkeypatch.setattr(align, "_record_outcome", lambda p, o: None)
    monkeypatch.setattr(align, "_audit_webhook_event", lambda *a, **k: None)
    out = align.align_webhook_secrets(rows_provider=lambda: rows,
                                      webhook_url="https://x", limit=1)
    assert out["total"] == 1 and out["aligned"] == 1
    assert calls == ["gitcode:o/cool", "gitcode:o/warm"]
