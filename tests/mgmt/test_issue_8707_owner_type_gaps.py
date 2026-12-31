import types


class _Lock:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_host_repo_github_personal_reuses_owner_type_and_invites_push(monkeypatch):
    """端点级：GitHub 个人仓预检已带 owner.type=User 时直接以 push 邀请，不再重查 owner.type。"""
    import src.domains.mgmt.routes.repos as repos_mod
    from src.domains.mgmt.user import repo_manager as rm

    seen = {"find": [], "setup": [], "invites": [], "owner_type_lookups": 0,
            "probe_owner_types": []}

    monkeypatch.setattr(
        "src.domains.mgmt.auth.credential_resolver.resolve_credential_detailed",
        lambda *a, **kw: types.SimpleNamespace(
            ok=True, token="tok-global-bot", source="global", degraded=[]))
    monkeypatch.setattr(repos_mod, "get_user_token_for",
                        lambda *a, **kw: "tok-user-oauth")
    monkeypatch.setattr(repos_mod, "with_oauth_token",
                        lambda u, p, fn, *a, **kw: fn("tok-user-oauth"))
    monkeypatch.setattr(repos_mod, "_repo_listable_providers",
                        lambda: ["github", "gitcode", "gitee", "gitlab"])
    monkeypatch.setattr(repos_mod, "_hosting_implemented_providers",
                        lambda: ["github", "gitcode", "gitee", "gitlab"])
    monkeypatch.setattr(repos_mod, "_host_status_marker",
                        lambda *a, **kw: (lambda *a, **kw: None))
    monkeypatch.setattr("src.api.session_store.ensure_default_agent_sessions",
                        lambda *a, **kw: None)
    monkeypatch.setattr("src.domains.runtime.onboarding.cleanup_stale_repo_data",
                        lambda *a, **kw: None)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                        lambda: "https://grape.example.com")
    monkeypatch.setattr("src.domains.mgmt.user.db._rebuild_webhook_url_for_provider",
                        lambda url, provider: url + "/webhook/" + provider)

    def _gh_req(method, url, token, *a, **kw):
        if url.endswith("/user"):
            return {"login": "alice"}
        if "/repos/alice/ghpersonal" in url:
            return {"owner": {"login": "alice", "type": "User"},
                    "permissions": {"admin": True}}
        raise AssertionError(url)

    monkeypatch.setattr(rm, "_github_req", _gh_req)
    monkeypatch.setattr(rm, "_dialect_of", lambda provider: "github_web")

    def _fake_add(token, owner, repo, username, permission="maintain"):
        seen["invites"].append((token, owner, repo, username, permission))
        return True, ""

    monkeypatch.setattr(rm, "get_collaborator_funcs",
                        lambda provider: (_fake_add, None))
    monkeypatch.setattr(rm, "accept_bot_invite", lambda *a, **kw: True)

    def _vcs_user_permission(*a, **kw):
        seen["probe_owner_types"].append(kw.get("owner_type", ""))
        ok = bool(seen["invites"])
        return {"is_maintainer": ok, "access_level": 50 if ok else 0}

    monkeypatch.setattr(rm, "vcs_user_permission", _vcs_user_permission)

    def _no_extra_owner_lookup(*a, **kw):
        seen["owner_type_lookups"] += 1
        return {"ok": False, "owner_type": "", "status": 503,
                "error": "should_not_be_called"}

    monkeypatch.setattr(rm, "get_github_repo_owner_type_status",
                        _no_extra_owner_lookup)

    def _find(token, owner, repo, url):
        seen["find"].append(token)
        return None

    def _setup(token, owner, repo, url, **kw):
        seen["setup"].append((token, kw))
        return 7870

    cfg = {
        "bot_token": "tok-global-bot",
        "bot_username": "grape_bot",
        "webhook_path_b": False,
        "webhook_dialect": "github_web",
        "find_webhook": _find,
        "setup_webhook": _setup,
        "remove_webhook": lambda *a, **kw: None,
        "db_token_field": "github_webhook_token",
        "db_bot_token_field": "bot_github_token",
        "setup_webhook_kwargs": lambda secret, wh_token, path_b: (
            {"webhook_secret": secret} if path_b else {}),
    }
    monkeypatch.setattr(
        "src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
        lambda provider: cfg)
    monkeypatch.setattr(repos_mod, "_persist_repo_bot_binding",
                        lambda *a, **kw: True)

    class _FakeUserDb:
        def __init__(self):
            self.added = []

        def add_managed_repo(self, *a, **kw):
            self.added.append(kw)

        def mark_user_repo_join(self, *a, **kw):
            return None

        def invalidate_user_repos(self, *a, **kw):
            return None

        def invalidate_org_cache(self, *a, **kw):
            return None

    fake_db = _FakeUserDb()
    monkeypatch.setattr(repos_mod, "user_db", fake_db)

    class _Body:
        full_name = "alice/ghpersonal"

    user = {"id": 9, "username": "u8707", "auth_type": "jwt"}
    out = repos_mod.host_repo(_Body(), user, provider="github")

    assert "托管" in out.get("message", ""), out
    assert seen["owner_type_lookups"] == 0, "预检已拿到 owner.type，不应重复 GET /repos"
    assert seen["invites"], "个人仓应发出机器人邀请"
    assert seen["invites"][0][4] == "push", seen["invites"]
    assert set(seen["probe_owner_types"]) == {"User"}, seen["probe_owner_types"]
    assert seen["setup"], "托管成功必须创建 webhook"
    assert fake_db.added, "托管成功必须落库 managed_repos"


def test_global_bot_token_swap_uses_old_bot_credential_for_github_owner_type(monkeypatch):
    """全局 bot token 切换：用旧 bot 凭据（已在仓库内）读 owner.type，再以正确权限邀请新 bot。"""
    import src.domains.mgmt.admin.config_store as cs
    import src.domains.mgmt.vcs as vcs
    import src.domains.mgmt.user.repo_manager as rm
    from src.kernel import session_manager

    seen = {"owner_lookups": [], "adds": [], "removes": [], "setups": []}

    class _FakeProvider:
        def get_repo_owner_type_status(self, token, owner, repo):
            return rm.get_github_repo_owner_type_status(token, owner, repo)

        def verify_token(self, token):
            return {"login": "new_bot"}

        def add_collaborator(self, token, owner, repo, username, permission=None):
            seen["adds"].append((token, owner, repo, username, permission))
            return True, ""

        def remove_webhook(self, *a, **kw):
            seen["removes"].append(a)
            return True

        def setup_webhook(self, token, owner, repo, url, **kw):
            seen["setups"].append((token, owner, repo, url, kw))
            return 9001

        def remove_collaborator(self, *a, **kw):
            return True

    monkeypatch.setattr(vcs, "create_provider", lambda provider: _FakeProvider())

    class _FakeCursor:
        def execute(self, *a, **kw):
            return None

        def fetchall(self):
            return [("github:alice/demo", "old_bot")]

    class _FakeDb:
        def cursor(self):
            return _FakeCursor()

        def commit(self):
            return None

    monkeypatch.setattr(session_manager, "db", _FakeDb())
    monkeypatch.setattr(session_manager, "db_lock", _Lock())
    monkeypatch.setattr(
        "src.domains.insight.public.repo_bot_credential_pairs",
        lambda: [("github:alice/demo", "bot_old")])
    monkeypatch.setattr("src.domains.mgmt.user.db._decrypt_repo_secret",
                        lambda raw: "bot_old")
    monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                        lambda: "https://grape.example.com")
    monkeypatch.setattr(
        "src.domains.mgmt.user.db._rebuild_webhook_url_for_provider",
        lambda url, provider: url + "/webhook/" + provider)
    monkeypatch.setattr("src.domains.mgmt.user.db._get_managed_webhook_id",
                        lambda repo_key: None)
    monkeypatch.setattr("src.domains.mgmt.user.db._encode_webhook_secret",
                        lambda s: "enc")
    monkeypatch.setattr("src.domains.mgmt.user.db._encrypt_repo_secret",
                        lambda s: "e")
    monkeypatch.setattr(cs, "_swap_webhook_secret",
                        lambda provider, new_token: (False, "secret"))
    monkeypatch.setattr(rm, "audit_webhook_write", lambda *a, **kw: None)
    monkeypatch.setattr(rm, "resolve_dialect", lambda provider: "github_web")

    def _owner_status(token, owner, repo):
        seen["owner_lookups"].append(token)
        if token == "bot_old":
            return {"ok": True, "owner_type": "User", "status": 200, "error": ""}
        return {"ok": False, "owner_type": "", "status": 404, "error": "not_found"}

    monkeypatch.setattr(rm, "get_github_repo_owner_type_status", _owner_status)

    cs.global_bot_token_swap("github", "bot_old", "bot_new")

    assert seen["owner_lookups"][0] == "bot_old", (
        f"应先用旧 bot 凭据（已在仓库内）读 owner.type，实际 {seen['owner_lookups']}")
    assert seen["adds"], "应邀请新 bot 为协作者"
    assert seen["adds"][0][3] == "new_bot"
    assert seen["adds"][0][4] == "push", (
        f"私有个人仓新 bot 需 push（Write）权限，实际 {seen['adds'][0][4]}")
    assert seen["setups"], "应创建新 webhook"


def test_resolve_invite_permission_per_owner_type(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm

    assert rm.resolve_invite_permission(
        "github", "OWNER", "alice", "personal", "User") == ("push", None)
    assert rm.resolve_invite_permission(
        "github", "OWNER", "acme", "orgrepo", "Organization") == ("maintain", None)
    assert rm.resolve_invite_permission(
        "gitee", "OWNER", "acme", "demo", "") == ("admin", None)
    assert rm.resolve_invite_permission(
        "gitlab", "OWNER", "acme", "demo", "") == ("maintainer", None)
    assert rm.resolve_invite_permission(
        "gitcode", "OWNER", "acme", "demo", "") == ("admin", None)