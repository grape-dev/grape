"""Issue #8312：Agent 身份契约（配置全局 bot 必用 bot；无全局 bot 才显式个人身份）。"""
from __future__ import annotations

import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "tests", "api"))
sys.path.insert(0, os.path.join(ROOT, "tests"))


def _card_raw(provider="gitcode"):
    path = os.path.join(ROOT, "configs", "platforms", f"{provider}.json")
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    return {k: v for k, v in raw.items() if not str(k).startswith("_")}


@pytest.fixture(autouse=True)
def _isolate_ports_and_caches(monkeypatch):
    from issue_3713_fakes import restore_ports, snapshot_ports
    import src.kernel.token_resolver as tr

    snap = snapshot_ports()
    if hasattr(tr, "clear_global_bot_config_cache"):
        tr.clear_global_bot_config_cache()
    if hasattr(tr, "clear_user_identity_audit_state"):
        tr.clear_user_identity_audit_state()
    try:
        yield
    finally:
        restore_ports(snap)
        if hasattr(tr, "clear_global_bot_config_cache"):
            tr.clear_global_bot_config_cache()
        if hasattr(tr, "clear_user_identity_audit_state"):
            tr.clear_user_identity_audit_state()


def test_platform_card_secret_mode_single_source_and_no_identity_switch():
    from src.domains.runtime.vcs.platform_card import build_platform_card

    card = build_platform_card("gitcode", _card_raw())
    assert card.webhook_secret_mode == "random_secret"
    assert card.webhook_path_b is True
    assert not hasattr(card, "agent_credential_mode")

    for provider in ("github", "gitee", "gitlab"):
        other = build_platform_card(provider, _card_raw(provider))
        assert _card_raw(provider).get("webhook_secret_mode") in ("random_secret", "token_compare")
        assert _card_raw(provider).get("agent_credential_mode") is None
        assert other.webhook_path_b is (other.webhook_secret_mode == "random_secret")

    raw = dict(_card_raw(), webhook_secret_mode="token_compare")
    split = build_platform_card("gitcode", raw)
    assert split.webhook_secret_mode == "token_compare"
    assert split.webhook_path_b is False
    from src.domains.mgmt.user.repo_manager import owner_webhook_mode, resolve_use_path_b
    assert resolve_use_path_b({"webhook_secret_mode": "random_secret"}, "bot") is True
    assert resolve_use_path_b({"webhook_secret_mode": "token_compare"}, "bot") is False
    assert owner_webhook_mode({"webhook_secret_mode": "token_compare",
                               "webhook_owner_required": False}, False) is False
    assert owner_webhook_mode({"webhook_secret_mode": "random_secret"}, False) is True
    gh = build_platform_card("github", _card_raw("github"))
    assert gh.webhook_owner_required is True


def _install(monkeypatch, world):
    from issue_3713_fakes import install
    import src.kernel.token_resolver as tr

    provider = install(monkeypatch, world)
    monkeypatch.setattr(tr, "_vcs_provider", type(
        "_P", (), {"create_provider_from_repo_key": staticmethod(lambda rk: provider)}))
    return provider


def test_token_resolver_path_b_global_bot_wins_over_owner(monkeypatch):
    from issue_3713_fakes import CredWorld
    from src.kernel.token_resolver import resolve_exec_token

    world = CredWorld(rc_value=None, host_user_id="owner-1",
                      user_tokens={"owner-1": "OWNER_PAT"},
                      global_bot="GLOBAL_BOT", host_username="grape_bot")
    _install(monkeypatch, world)

    res = resolve_exec_token("gitcode:acme/demo")
    assert res.token == "GLOBAL_BOT"
    assert res.level == "global_bot"
    assert res.credential_level == "global_bot"
    assert res.agent_identity == "bot"


def test_token_resolver_path_b_repo_bot_preferred_over_global(monkeypatch):
    from issue_3713_fakes import CredWorld
    from src.kernel.token_resolver import resolve_exec_token

    world = CredWorld(rc_value="RC_BOT", host_user_id="owner-1",
                      user_tokens={"owner-1": "OWNER_PAT"},
                      global_bot="GLOBAL_BOT", host_username="grape_bot")
    _install(monkeypatch, world)

    res = resolve_exec_token("gitcode:acme/demo")
    assert res.token == "RC_BOT"
    assert res.level == "rc_bot"
    assert res.agent_identity == "bot"


def test_token_resolver_global_bot_expired_blocks_owner_fallback(monkeypatch):
    from issue_3713_fakes import CredWorld
    from src.kernel.token_resolver import resolve_exec_token

    world = CredWorld(rc_value=None, host_user_id="owner-1",
                      user_tokens={"owner-1": "OWNER_PAT"},
                      global_bot="GLOBAL_BOT", global_status="expired",
                      host_username="grape_bot")
    _install(monkeypatch, world)

    res = resolve_exec_token("gitcode:acme/demo")
    assert res.token == ""
    assert res.stage == "bot_permission_required"


def test_token_resolver_no_global_bot_marks_user_owner_and_audits(monkeypatch):
    from issue_3713_fakes import CredWorld
    from src.kernel.token_resolver import resolve_exec_token
    import src.kernel.security_audit as sa

    audit_calls = []
    monkeypatch.setattr(sa, "emit",
                        lambda _evt, detail=None, **_kw: audit_calls.append(detail or {}))
    world = CredWorld(rc_value=None, host_user_id="owner-1",
                      user_tokens={"owner-1": "OWNER_PAT"},
                      global_bot="", host_username="grape_bot")
    _install(monkeypatch, world)

    res = resolve_exec_token("gitcode:acme/demo")
    assert res.token == "OWNER_PAT"
    assert res.level == "user"
    assert res.credential_level == "user"
    assert res.agent_identity == "owner"
    assert any(c.get("credential_level") == "user"
               and c.get("agent_identity") == "owner" for c in audit_calls)


def test_get_bot_identity_token_path_b_includes_global_bot(monkeypatch):
    from issue_3713_fakes import CredWorld
    import src.kernel.token_resolver as tr

    world = CredWorld(rc_value=None, host_user_id="owner-1",
                      user_tokens={"owner-1": "OWNER_PAT"},
                      global_bot="GLOBAL_BOT", host_username="grape_bot")
    _install(monkeypatch, world)
    assert tr.get_bot_identity_token("gitcode:acme/demo") == "GLOBAL_BOT"

    world.rc_value = "RC_BOT"
    tr.invalidate_repo_bot_token_cache()
    assert tr.get_bot_identity_token("gitcode:acme/demo") == "RC_BOT"


def test_ensure_bot_identity_for_hosting_persists_or_blocks(monkeypatch):
    from fastapi import HTTPException
    from src.domains.mgmt.routes import repos as R
    from src.domains.mgmt.user import repo_manager as rm
    import src.domains.mgmt.user.db as udb
    import src.domains.mgmt.auth.audit as audit

    persisted, audits, invites = {}, [], []
    monkeypatch.setattr(udb, "update_managed_repo_bot_username",
                        lambda rk, name: persisted.setdefault("bot_username", name) or True)
    monkeypatch.setattr(udb, "set_repo_bot_credential_encrypted",
                        lambda rk, tok: persisted.setdefault("bot_token", tok) or True)
    monkeypatch.setattr(audit, "log_audit",
                        lambda event_type, **kw: audits.append((event_type, kw.get("detail"))))
    monkeypatch.setattr(rm, "get_collaborator_funcs",
                        lambda provider: (lambda *a, **k: invites.append(a) or (True, ""), None))
    monkeypatch.setattr(rm, "accept_bot_invite", lambda *a, **k: True)
    monkeypatch.setattr(rm, "vcs_user_permission",
                        lambda *a, **k: {"is_maintainer": bool(invites),
                                         "access_level": 40 if invites else 20})

    out = R._ensure_bot_identity_for_hosting(
        "gitcode:acme/demo", "acme", "demo", "BOT", "grape_bot", "OWNER", "gitcode")
    assert out["identity"] == "bot"
    assert invites
    assert persisted == {"bot_username": "grape_bot", "bot_token": "BOT"}

    monkeypatch.setattr(rm, "get_collaborator_funcs",
                        lambda provider: (lambda *a, **k: (False, "denied"), None))
    monkeypatch.setattr(rm, "vcs_user_permission",
                        lambda *a, **k: {"is_maintainer": False, "access_level": 20})
    with pytest.raises(HTTPException) as ei:
        R._ensure_bot_identity_for_hosting(
            "gitcode:acme/demo", "acme", "demo", "BOT", "grape_bot", "OWNER", "gitcode")
    assert ei.value.status_code == 409
    assert ei.value.detail["error_code"] == "bot_permission_required"
    assert audits and audits[-1][0] == "bot_permission_required"


def test_base_owner_fallback_blocked_when_global_bot_configured(monkeypatch):
    from src.domains.mgmt.vcs import base as B
    import src.kernel.token_resolver as tr

    monkeypatch.setattr(tr, "global_bot_configured", lambda p: True)
    assert B._owner_fallback_allowed("github") is False


def test_base_owner_fallback_fail_closed_on_probe_error(monkeypatch):
    from src.domains.mgmt.vcs import base as B
    import src.kernel.token_resolver as tr

    def _boom(p):
        raise RuntimeError("db down")
    monkeypatch.setattr(tr, "global_bot_configured", _boom)
    assert B._owner_fallback_allowed("github") is False


def test_token_resolver_all_entry_points_block_when_global_bot_undecryptable(monkeypatch):
    from issue_3713_fakes import CredWorld
    from src.kernel.token_resolver import TokenResolver, global_bot_configured

    world = CredWorld(rc_value=None, host_user_id="owner-1",
                      user_tokens={"owner-1": "OWNER_PAT"},
                      global_bot="GLOBAL_BOT", global_bot_undecryptable=True,
                      host_username="grape_bot")
    provider = _install(monkeypatch, world)
    assert global_bot_configured(provider) is True
    assert global_bot_configured("gitcode") is True
    resolver = TokenResolver(provider)
    assert resolver.get_token("gitcode:acme/demo") == ""
    res = resolver.resolve("gitcode:acme/demo")
    assert res.token == "" and res.stage == "bot_permission_required"
    cfg = resolver.resolve_config_level("gitcode:acme/demo")
    assert cfg.token == "" and cfg.level == "" and cfg.stage == "bot_permission_required"


def test_ensure_bot_maintainer_gitlab_capability(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm
    import src.domains.mgmt.vcs as vcs

    class _Adapter:
        def __init__(self):
            self.added = []
        def add_collaborator(self, token, owner, repo, username, permission="maintainer"):
            self.added.append(username)
            return True
        def get_collaborator_permission(self, token, owner, repo, username):
            return {"access_level": 40, "permission": "admin"}

    adapter = _Adapter()
    monkeypatch.setattr(vcs, "create_provider", lambda provider: adapter)
    assert "gitlab_v4" in rm._COLLAB_FUNC_NAMES
    assert "gitlab_v4" in rm._BOT_MAINTAINER_NAMES
    assert "gitlab_v4" in rm._ACCEPT_NAMES
    out = rm.ensure_bot_maintainer(
        "gitlab", "grp", "proj", "BOT", "grape_bot", "OWNER")
    assert out["ok"] is True


def test_auto_upgrade_probe_failure_blocks_without_bot_write(monkeypatch):
    import src.domains.mgmt.user.db as udb
    from src.domains.mgmt.user import repo_manager as rm

    audits, updates = [], []
    monkeypatch.setattr(udb, "_query_path_b_repos",
                        lambda provider: [{"repo_key": "gitcode:o/r",
                                           "repo_owner": "o", "repo_name": "r",
                                           "host_user_id": "10"}])
    monkeypatch.setattr("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id",
                        lambda uid: {"username": "owner"})
    monkeypatch.setattr("src.api.deps.get_user_token_for", lambda *a, **k: "OWNER")
    monkeypatch.setattr(rm, "ensure_bot_maintainer",
                        lambda *a, **k: {"ok": False, "reason": "permission_probe_failed"})
    monkeypatch.setattr(udb, "_update_repo_bot_token",
                        lambda *a, **k: updates.append((a, k)))
    monkeypatch.setattr(udb, "set_meta_value", lambda k, v: True)
    monkeypatch.setattr("src.domains.mgmt.auth.audit.log_audit",
                        lambda evt, **kw: audits.append((evt, kw.get("detail"))))
    out = udb.auto_upgrade_path_b_repos("gitcode", "BOT", "grape_bot")
    assert out["upgraded"] == 0
    assert out["blocked"][0]["reason"] == "bot_permission_required"
    assert not updates
    assert any(e == "path_b_blocked" for e, _ in audits)


def test_auto_upgrade_webhook_failure_blocks_not_bot(monkeypatch):
    import src.domains.mgmt.user.db as udb
    from src.domains.mgmt.user import repo_manager as rm

    updates, audits = [], []
    monkeypatch.setattr(udb, "_query_path_b_repos",
                        lambda provider: [{"repo_key": "gitcode:o/r",
                                           "repo_owner": "o", "repo_name": "r",
                                           "host_user_id": "10"}])
    monkeypatch.setattr("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id",
                        lambda uid: {"username": "owner"})
    monkeypatch.setattr("src.api.deps.get_user_token_for", lambda *a, **k: "OWNER")
    monkeypatch.setattr(rm, "ensure_bot_maintainer",
                        lambda *a, **k: {"ok": True, "access_level": 40})
    monkeypatch.setattr(udb, "_rebuild_webhook_with_bot_token", lambda *a, **k: None)
    monkeypatch.setattr(udb, "_update_repo_bot_token",
                        lambda *a, **k: updates.append((a, k)))
    monkeypatch.setattr(udb, "set_meta_value", lambda k, v: True)
    monkeypatch.setattr("src.domains.mgmt.auth.audit.log_audit",
                        lambda evt, **kw: audits.append((evt, kw.get("detail"))))
    out = udb.auto_upgrade_path_b_repos("gitcode", "BOT", "grape_bot")
    assert out["upgraded"] == 0
    assert out["blocked"][0]["reason"] == "webhook_rebuild_failed"
    assert not updates
    assert any(e == "path_b_blocked" for e, _ in audits)


def test_bot_actor_self_loop_still_recognized_after_identity_switch(monkeypatch):
    from src.kernel.token_resolver import GlobalBotTokenHandler, TokenResult
    from issue_3713_fakes import CredWorld, FakeProvider, install

    install(monkeypatch, CredWorld(host_username="grape_bot"))
    res = TokenResult(token="T", level="global_bot",
                      provider=FakeProvider(provider_name="gitcode"),
                      repo_key="gitcode:acme/demo")
    handler = GlobalBotTokenHandler()
    assert handler.is_self_loop_actor("grape_bot", "issue_comment", res) is True
    assert handler.is_self_loop_actor("someone", "issue_comment", res) is False


def test_path_b_self_loop_fallback_after_identity_switch(monkeypatch):
    from src.kernel.token_resolver import TokenResolver, TokenResult
    from src.domains.runtime.pipeline import event_pipeline as ep
    import src.domains.mgmt.public as mp

    monkeypatch.setattr(mp, "create_provider_from_repo_key", lambda rk: None)
    monkeypatch.setattr(mp, "get_host_vcs_username", lambda rk: "owner-login")
    monkeypatch.setattr(ep, "check_running_task", lambda rk, issue: True, raising=False)

    monkeypatch.setattr(TokenResolver, "resolve_config_level",
                        lambda self, rk: TokenResult(level="global_bot"))
    assert ep._is_path_b_self_loop(
        "gitcode:acme/demo", "owner-login", "issue_comment", "1") is False

    monkeypatch.setattr(TokenResolver, "resolve_config_level",
                        lambda self, rk: TokenResult(level="user"))
    assert ep._is_path_b_self_loop(
        "gitcode:acme/demo", "owner-login", "issue_comment", "1") is True


def test_blocked_repo_list_visible_in_management(monkeypatch):
    import contextlib
    import src.domains.mgmt.user.db as udb

    class _Cursor:
        def execute(self, *a, **k):
            return self
        def fetchall(self):
            return []
    class _Db:
        def cursor(self):
            return _Cursor()
    monkeypatch.setattr(udb, "get_meta_value",
                        lambda k: '[{"repo_key":"gitcode:o/r","reason":"bot_permission_required"}]'
                        if k == "path_b_blocked_repos_gitcode" else "")
    monkeypatch.setattr(udb, "db_lock", lambda: contextlib.nullcontext())
    monkeypatch.setattr(udb, "_mg_db", _Db())
    rows = udb.get_path_b_blocked_repos("gitcode")
    assert rows and rows[0]["repo_key"] == "gitcode:o/r"
    assert rows[0]["agent_identity"] == "blocked"


def test_validate_repo_bot_credential_agent_write_thresholds(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm
    import src.domains.mgmt.vcs as vcs

    def _gh(perms):
        monkeypatch.setattr(rm, "_github_req", lambda *a, **k: {"permissions": perms})
        return rm.validate_repo_bot_credential("github", "T", "o", "r", "bot")

    for role in ("push", "maintain", "admin"):
        res = _gh({role: True})
        assert res["state"] == "valid" and res["usable"] is True
    assert _gh({"pull": True})["state"] == "invalid"

    class _GL:
        def __init__(self, level):
            self.level = level
        def get_collaborator_permission(self, *a, **k):
            return {"access_level": self.level, "permission": ""}

    for level in (30, 40):
        monkeypatch.setattr(vcs, "create_provider", lambda p, l=level: _GL(l))
        assert rm.validate_repo_bot_credential(
            "gitlab", "T", "o", "r", "bot")["usable"] is True
    monkeypatch.setattr(vcs, "create_provider", lambda p: _GL(20))
    assert rm.validate_repo_bot_credential(
        "gitlab", "T", "o", "r", "bot")["state"] == "invalid"

    for provider in ("gitcode", "gitee"):
        for level, usable in ((20, False), (30, True), (40, True), (50, True)):
            monkeypatch.setattr(rm, "_req", lambda *a, **k: {
                "access_level": level, "permission": "write" if level >= 30 else ""})
            res = rm.validate_repo_bot_credential(
                provider, "T", "o", "r", "bot")
            assert res["usable"] is usable, (provider, level, res)


def test_validate_valid_push_bot_not_deleted_and_management_check_triggers_invite(monkeypatch):
    from src.domains.mgmt.routes import repos as R
    from src.domains.mgmt.user import repo_manager as rm
    import src.domains.mgmt.vcs as vcs
    import src.domains.mgmt.auth.audit as audit

    deleted, invites, audits = [], [], []
    class _GL:
        def get_collaborator_permission(self, *a, **k):
            return {"access_level": 30, "permission": ""}
    monkeypatch.setattr(vcs, "create_provider", lambda p: _GL())

    def _add(token, owner, repo, username, perm="maintainer"):
        invites.append((token, username, perm))
        return True, ""
    monkeypatch.setattr(rm, "get_collaborator_funcs",
                        lambda p: (_add, lambda *a, **k: True))
    monkeypatch.setattr(rm, "accept_bot_invite", lambda *a, **k: True)
    monkeypatch.setattr(rm, "vcs_user_permission",
                        lambda *a, **k: {"is_maintainer": bool(invites), "access_level": 40 if invites else 30})
    monkeypatch.setattr(rm, "invalidate_repo_bot_credentials",
                        lambda *a, **k: deleted.append(a) or {})
    monkeypatch.setattr(audit, "log_audit",
                        lambda evt, **kw: audits.append((evt, kw.get("detail"))))

    monkeypatch.setattr(rm, "_req", lambda *a, **k: {"access_level": 30, "permission": ""})
    monkeypatch.setattr("src.domains.insight.public.repo_credential_value", lambda rk, ct: "T")
    monkeypatch.setattr("src.domains.insight.public.delete_repo_credential_value",
                        lambda rk, ct: deleted.append((rk, ct)) or 1)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_managed_repo_bot_username",
                        lambda rk: "bot")
    monkeypatch.setattr("src.domains.mgmt.user.db.set_repo_bot_credential_encrypted",
                        lambda *a, **k: True)
    monkeypatch.setattr("src.domains.mgmt.user.db.update_managed_repo_bot_username",
                        lambda *a, **k: True)
    val = R._validate_and_maybe_invalidate_rc(
        "gitlab", "T", "o", "r", "bot", "gitlab:o/r", "test")
    assert val["usable"] is True
    assert deleted == []
    out = R._ensure_bot_identity_for_hosting(
        "gitlab:o/r", "o", "r", "T", "bot", "OWNER", "gitlab",
        credential_level="rc_bot")
    assert out["identity"] == "bot"
    assert invites and invites[0][2] == "maintainer"
    assert any(e == "bot_permission_required" for e, _ in audits) is False


def test_management_threshold_helpers(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm
    import src.domains.mgmt.vcs as vcs

    monkeypatch.setattr(rm, "get_github_repo_permissions",
                        lambda *a, **k: {"push": True, "maintain": False, "admin": False})
    assert rm.bot_is_maintainer("github", "T", "o", "r", "bot") is False
    monkeypatch.setattr(rm, "get_github_repo_permissions",
                        lambda *a, **k: {"push": True, "maintain": True, "admin": False})
    assert rm.bot_is_maintainer("github", "T", "o", "r", "bot") is True

    for level, expected in ((30, False), (40, True), (50, True)):
        monkeypatch.setattr(rm, "get_member_permission",
                            lambda *a, l=level, **k: {"access_level": l})
        assert rm.bot_is_maintainer("gitcode", "T", "o", "r", "bot") is expected
        monkeypatch.setattr(rm, "vcs_user_permission",
                            lambda *a, l=level, e=expected, **k: {"is_maintainer": e,
                                                                  "access_level": l})
        assert rm.bot_is_maintainer("gitee", "T", "o", "r", "bot") is expected

        class _GL:
            def get_collaborator_permission(self, *a, **k):
                return {"access_level": level}
        monkeypatch.setattr(vcs, "create_provider", lambda p: _GL())
        assert rm.bot_is_maintainer("gitlab", "T", "o", "r", "bot") is expected


def test_owner_fallback_audit_structured(monkeypatch):
    from src.domains.mgmt.vcs import base as B
    import src.domains.mgmt.auth.audit as audit

    audits = []
    monkeypatch.setattr(audit, "log_audit",
                        lambda evt, **kw: audits.append((evt, kw.get("detail"))))
    B._audit_owner_identity_fallback("gitcode:o/r", "gitcode", "o")
    assert audits and audits[-1][1]["credential_level"] == "user"
    assert audits[-1][1]["agent_identity"] == "owner"


def test_identity_flag_env_does_not_bypass_blocking(monkeypatch):
    import src.kernel.token_resolver as tr
    from issue_3713_fakes import CredWorld

    monkeypatch.setenv("GRAPE_AGENT_IDENTITY_ENFORCE", "0")
    world = CredWorld(rc_value=None, host_user_id="owner-1",
                      user_tokens={"owner-1": "OWNER_PAT"},
                      global_bot="GLOBAL_BOT", global_status="expired",
                      host_username="grape_bot")
    _install(monkeypatch, world)
    res = tr.resolve_exec_token("gitcode:acme/demo")
    assert res.token == "" and res.stage == "bot_permission_required"


def test_get_task_token_prefers_bot_and_blocks_owner_bypass(monkeypatch):
    from issue_3713_fakes import CredWorld
    import src.domains.mgmt.user.db as udb

    world = CredWorld(rc_value=None, host_user_id="owner-1",
                      user_tokens={"owner-1": "OWNER_PAT"},
                      global_bot="GLOBAL_BOT", host_username="grape_bot")
    _install(monkeypatch, world)
    task = {"repo_key": "gitcode:acme/demo", "repo_gitcode_token": "OWNER_PAT"}
    assert udb.get_task_token(task) == "GLOBAL_BOT"

    world2 = CredWorld(rc_value=None, host_user_id="owner-1",
                       user_tokens={"owner-1": "OWNER_PAT"},
                       global_bot="GLOBAL_BOT", global_status="expired",
                       host_username="grape_bot")
    _install(monkeypatch, world2)
    assert udb.get_task_token(task) == ""


def test_bot_resolution_audit_has_credential_level_and_identity(monkeypatch):
    from issue_3713_fakes import CredWorld
    import src.kernel.security_audit as sa
    from src.kernel.token_resolver import resolve_exec_token

    audits = []
    monkeypatch.setattr(sa, "emit",
                        lambda evt, detail=None, **_kw: audits.append((evt, detail or {})))
    world = CredWorld(rc_value=None, host_user_id="owner-1",
                      user_tokens={"owner-1": "OWNER_PAT"},
                      global_bot="GLOBAL_BOT", host_username="grape_bot")
    _install(monkeypatch, world)
    resolve_exec_token("gitcode:acme/demo")
    assert any(d.get("credential_level") == "global_bot"
               and d.get("agent_identity") == "bot" for _, d in audits)


def test_repair_owner_fallback_writes_blocked_meta(monkeypatch):
    import src.domains.mgmt.user.repo_manager as rm
    import src.domains.mgmt.user.db as udb
    import src.domains.mgmt.auth.audit as audit

    metas, audits = [], []
    monkeypatch.setattr(rm, "inventory_owner_fallback_repos", lambda p: [{
        "repo_key": "gitcode:o/r", "repo_owner": "o", "repo_name": "r",
        "host_user_id": "10"}])
    monkeypatch.setattr(rm, "get_hosting_provider_config", lambda p: {
        "bot_token": "GLOBAL_BOT", "bot_username": "grape_bot",
        "db_bot_token_field": "bot", "db_token_field": "webhook"})
    monkeypatch.setattr(rm, "ensure_bot_maintainer",
                        lambda *a, **k: {"ok": False, "reason": "permission_probe_failed"})
    monkeypatch.setattr(udb, "set_meta_value", lambda k, v: metas.append((k, v)))
    monkeypatch.setattr(audit, "log_audit",
                        lambda evt, **kw: audits.append((evt, kw.get("detail") or {})))
    out = rm.repair_owner_fallback_repos(
        "gitcode", dry_run=False, host_token_getter=lambda uid: "OWNER")
    assert out["fallback"][0]["repo_key"] == "gitcode:o/r"
    assert any(k == "path_b_blocked_repos_gitcode" and "gitcode:o/r" in v
               for k, v in metas)


def test_get_github_token_blocks_owner_fallback_under_enforcement(monkeypatch):
    import src.domains.mgmt.user.db as udb
    import src.kernel.token_resolver as tr
    import src.domains.mgmt.auth.grape_account_db as gdb

    monkeypatch.setattr(tr.TokenResolver, "get_token", lambda self, rk: "")
    monkeypatch.setattr(tr, "global_bot_identity_required", lambda rk: True)
    hit = []
    monkeypatch.setattr(gdb, "get_grape_account_by_username",
                        lambda u: hit.append(u) or None)
    assert udb.get_github_token("github:acme/demo") == ""
    assert hit == []


def test_agent_identity_management_surfaces_wire_spans_profile_and_metrics(monkeypatch):
    import contextlib
    from prometheus_client import CollectorRegistry
    from src.kernel import agent_identity_metrics as aim
    from src.kernel import otel, profiling
    from src.domains.mgmt.routes import repos as R
    from src.domains.mgmt.user import repo_manager as rm
    import src.domains.mgmt.user.db as udb

    spans, profiles = [], []
    monkeypatch.setattr(
        R, "feature_span",
        lambda name, attrs=None: spans.append(name) or contextlib.nullcontext())
    monkeypatch.setattr(
        R, "feature_profile",
        lambda labels=None: profiles.append(labels or {}) or contextlib.nullcontext())
    monkeypatch.setattr(
        otel, "feature_span",
        lambda name, attrs=None: spans.append(name) or contextlib.nullcontext())
    monkeypatch.setattr(
        profiling, "feature_profile",
        lambda labels=None: profiles.append(labels or {}) or contextlib.nullcontext())
    monkeypatch.setattr(rm, "_inventory_owner_fallback_repos_impl", lambda p: [])
    monkeypatch.setattr(rm, "_repair_owner_fallback_repos_impl",
                        lambda p, dry_run=True, host_token_getter=None,
                        actor_user_id="":
                        {"repaired": [], "fallback": []})
    monkeypatch.setattr(udb, "get_path_b_blocked_repos", lambda *a, **k: [])
    registry = CollectorRegistry()
    assert aim.install(registry) is True

    R.list_agent_identity_inventory("gitcode", user={"id": "u1"})
    R.run_agent_identity_repair(
        {"provider": "github", "dry_run": True}, user={"id": "u1"})
    R.list_blocked_agent_identity_repos(
        provider="gitlab", offset=0, limit=10, user={"id": "u1", "org_id": ""})
    for name in ("repo.agent_identity.inventory",
                 "repo.agent_identity.repair",
                 "repo.agent_identity.blocked"):
        assert name in spans
    assert any(p.get("feature") == "repo_agent_identity"
               and p.get("operation") == "inventory" for p in profiles)
    for provider, operation in (("gitcode", "inventory"),
                                ("github", "repair"),
                                ("gitlab", "blocked")):
        assert registry.get_sample_value(
            aim.OPERATIONS_METRIC,
            {"operation": operation, "outcome": "ok", "provider": provider}) == 1.0
