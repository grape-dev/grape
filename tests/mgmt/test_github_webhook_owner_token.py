import os
import re

import pytest

from src.domains.mgmt.routes import repos


class TestOwnerWebhookMode:
    def test_github_dialect_forces_owner_token_even_with_global_bot(self):
        assert repos._owner_webhook_mode({"webhook_dialect": "github_web"}, False) is True

    def test_v5_dialect_keeps_path_a(self):
        assert repos._owner_webhook_mode({"webhook_dialect": "gitee_v5"}, False) is False

    def test_path_b_always_owner(self):
        assert repos._owner_webhook_mode({}, True) is True
        assert repos._owner_webhook_mode(None, True) is True

    def test_gitlab_dialect_relies_on_path_b_flag(self):
        assert repos._owner_webhook_mode({"webhook_dialect": "gitlab_v4"}, False) is False
        assert repos._owner_webhook_mode({"webhook_dialect": "gitlab_v4"}, True) is True

    def test_empty_config_is_path_a(self):
        assert repos._owner_webhook_mode({}, False) is False
        assert repos._owner_webhook_mode(None, False) is False



class TestWebhookPermissionError:
    def test_create_hook_404_is_permission_error(self):
        err = RuntimeError(
            'GitHub API POST https://api.github.com/repos/o/r/hooks failed (404): '
            '{"message":"Not Found"}')
        assert repos._is_webhook_permission_error(err, "github_web") is True

    def test_delete_hook_403_is_permission_error(self):
        err = RuntimeError(
            'GitHub API DELETE https://api.github.com/repos/o/r/hooks/123 failed (403): {}')
        assert repos._is_webhook_permission_error(err, "github_web") is True

    def test_repo_lookup_404_is_not_hook_error(self):
        err = RuntimeError(
            'GitHub API GET https://api.github.com/repos/o/r failed (404): '
            '{"message":"Not Found"}')
        assert repos._is_webhook_permission_error(err, "github_web") is False

    def test_unrelated_exception_is_not_hook_error(self):
        assert repos._is_webhook_permission_error(RuntimeError("boom"), "github_web") is False

    def test_error_text_is_actionable(self):
        text = repos._host_error_text("webhook_permission_denied")
        assert "管理员" in text
        assert "webhook" in text

    def test_classify_still_reports_repo_not_found_for_plain_404(self):
        err = RuntimeError('GitHub API GET https://api.github.com/repos/o/r failed (404): {}')
        assert repos._classify_host_error(err) == "repo_not_found"



_REPOS_SRC_PATH = os.path.join(
    os.path.dirname(__file__), "..", "..", "src", "domains", "mgmt", "routes", "repos.py")


def _repos_source() -> str:
    with open(_REPOS_SRC_PATH, encoding="utf-8") as f:
        return f.read()


def _func_body(src: str, name: str) -> str:
    start = src.index(f"def {name}(")
    rest = src[start:]
    nxt = re.search(r"\n@router\.|\ndef [a-z_]+\(.*\).*:\n", rest[10:])
    return rest[: nxt.start() + 10] if nxt else rest


class TestHostRepoWiring:
    def setup_method(self, _method):
        self.body = _func_body(_repos_source(), "host_repo")

    def test_create_hook_uses_owner_token(self):
        assert ('hook_id = _hcfg["setup_webhook"](\n'
                '                _gh_hook_token, owner, repo_name, webhook_url') in self.body

    def test_create_hook_never_uses_resolver_token(self):
        assert "api_token, owner, repo_name, webhook_url" not in self.body

    def test_create_hook_secret_is_always_generated(self):
        assert "if not _gh_webhook_secret:" in self.body
        assert "_new_webhook_secret()" in self.body

    def test_db_webhook_token_column_written_empty(self):
        assert '_gh_db_wh_token = ""' in self.body

    def test_remove_hook_uses_owner_token(self):
        assert "remove_args_provider=lambda: (_path_b_owner_token(), owner, repo_name)" in self.body
        assert "_gh_hook_token = _path_b_owner_token()" in self.body

    def test_failure_classified_with_github_dialect(self):
        assert '_classify_host_failure(e, "github_web")' in self.body


class TestCreateAfterHostWiring:
    def setup_method(self, _method):
        self.body = _func_body(_repos_source(), "create_new_repo")

    def test_owner_mode_derived_from_dialect(self):
        assert "_owner_webhook = _owner_webhook_mode(_hcfg, _use_path_b)" in self.body

    def test_failure_classification_passes_dialect(self):
        assert '_classify_host_failure(' in self.body
        assert 'e, _hcfg.get("webhook_dialect", ""), use_path_b=_use_path_b' in self.body


class TestRepairHostWiring:
    def setup_method(self, _method):
        self.body = _func_body(_repos_source(), "repair_host")

    def test_owner_mode_derived_from_dialect(self):
        assert "_owner_webhook = _owner_webhook_mode(_cfg, _use_path_b)" in self.body

    def test_hook_token_follows_owner_mode(self):
        assert "_wh_token = api_token if _owner_webhook else _effective_bot_token" in self.body

    def test_setup_kwargs_follow_owner_mode(self):
        assert '_cfg["setup_webhook_kwargs"](_wh_password, _effective_bot_token, _owner_webhook)' in self.body

    def test_failure_classification_passes_dialect(self):
        assert '_classify_host_failure(' in self.body
        assert '_we, _cfg.get("webhook_dialect", ""), use_path_b=_use_path_b' in self.body


class TestDialectScopedClassification:

    HOOK_404 = ('GitHub API POST https://api.github.com/repos/o/r/hooks failed (404): '
                '{"message":"Not Found"}')
    V5_HOOK_404 = 'GitCode API POST https://gitcode.com/api/v5/repos/o/r/hooks failed (404): {"message":"Not Found"}'
    HOOK_401 = 'GitHub API POST https://api.github.com/repos/o/r/hooks failed (401): {"message":"Bad credentials"}'

    def test_github_hook_404_is_permission_error(self):
        assert repos._classify_host_failure(RuntimeError(self.HOOK_404), "github_web") == "webhook_permission_denied"

    def test_v5_hook_404_stays_repo_not_found(self):
        assert repos._classify_host_failure(RuntimeError(self.V5_HOOK_404), "gitee_v5") == "repo_not_found"

    def test_no_dialect_keeps_legacy_classification(self):
        assert repos._classify_host_failure(RuntimeError(self.HOOK_404)) == "repo_not_found"

    def test_github_hook_401_is_credential_expired(self):
        assert repos._classify_host_failure(RuntimeError(self.HOOK_401), "github_web") == "webhook_credential_expired"

    def test_v5_hook_401_keeps_permission_denied(self):
        err = RuntimeError(self.V5_HOOK_404.replace("(404)", "(401)"))
        assert repos._classify_host_failure(err, "gitee_v5") == "permission_denied"

    def test_permission_error_marker_is_github_only(self):
        assert repos._is_webhook_permission_error(RuntimeError(self.HOOK_404), "github_web") is True
        assert repos._is_webhook_permission_error(RuntimeError(self.V5_HOOK_404), "gitee_v5") is False
        assert repos._is_webhook_permission_error(RuntimeError(self.V5_HOOK_404)) is False

    def test_retry_whitelist_covers_v5_404_only(self):
        assert "repo_not_found" in repos._HOST_AFTER_CREATE_RETRYABLE
        assert "webhook_permission_denied" not in repos._HOST_AFTER_CREATE_RETRYABLE
        assert "webhook_credential_expired" not in repos._HOST_AFTER_CREATE_RETRYABLE

    def test_credential_expired_text_is_reauth_actionable(self):
        text = repos._host_error_text("webhook_credential_expired")
        assert "401" in text
        assert "重新" in text


class TestProviderConfig:
    def test_hosting_config_exposes_webhook_dialect(self):
        path = os.path.join(
            os.path.dirname(__file__), "..", "..", "src", "domains", "mgmt", "user",
            "repo_manager.py")
        with open(path, encoding="utf-8") as f:
            src = f.read()
        body = _func_body(src, "get_hosting_provider_config")
        assert '"webhook_dialect": _wd' in body


class TestCreateEntryBehavior:

    REPO_KEY = "github:owner/ghrepo4787"

    def _clean(self):
        from src.kernel.session_manager import db, db_lock

        with db_lock:
            c = db.cursor()
            for sql in ("DELETE FROM managed_repos WHERE repo_key=?",
                        "DELETE FROM user_repos WHERE repo_key=?"):
                try:
                    c.execute(sql, (self.REPO_KEY,))
                except Exception:
                    pass
            db.commit()

    def _row(self):
        from src.kernel.session_manager import db, db_lock

        with db_lock:
            return db.cursor().execute(
                "SELECT webhook_id, github_webhook_token, webhook_secret, host_status "
                "FROM managed_repos WHERE repo_key=?", (self.REPO_KEY,)).fetchone()

    def _patches(self, monkeypatch, seen):
        from src.domains.mgmt.routes import repos as repos_mod

        monkeypatch.setattr(repos_mod, "get_user_token_for",
                            lambda username, user_id=0, provider="": "tok-submitter")
        monkeypatch.setattr(repos_mod, "_fetch_and_cache", lambda *a, **kw: [])
        monkeypatch.setattr("src.api.session_store.ensure_default_agent_sessions",
                            lambda *a, **kw: None)
        monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                            lambda: "http://localhost:8080/webhook/github")

        class _StubProv:
            def create_repo(self, api_token="", name="", description="", private=False, **kw):
                return {"full_name": "owner/ghrepo4787", "owner": "owner", "name": name}

        monkeypatch.setattr("src.domains.mgmt.vcs.create_provider", lambda provider="": _StubProv())

        def _find(token, owner, repo, url):
            seen["find"].append(token)
            return None

        def _setup(token, owner, repo, url, **kw):
            seen["setup"].append((token, kw))
            return 4787

        cfg = {
            "bot_token": "tok-global-bot",
            "bot_username": "grape_bot",
            "webhook_path_b": False,
            "webhook_dialect": "github_web",
            "find_webhook": _find,
            "setup_webhook": _setup,
            "remove_webhook": lambda *a, **kw: seen["remove"].append(a[0]),
            "db_token_field": "github_webhook_token",
            "db_bot_token_field": "bot_github_token",
            "setup_webhook_kwargs": lambda secret, wh_token, path_b: (
                {"webhook_secret": secret} if path_b else {}),
        }
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
            lambda provider: cfg)
        monkeypatch.setattr(repos_mod, "_host_after_create_sleep", lambda s: None)

    def _call(self):
        from src.domains.mgmt.routes.repos import create_new_repo, CreateRepoBody

        user = {"id": 7, "username": "u4787", "auth_type": "jwt"}
        body = CreateRepoBody(name="ghrepo4787", provider="github", host_after_create=True)
        return create_new_repo(body, user)

    def test_rebuild_path_audits_after_rebuild(self, monkeypatch):
        self._clean()
        seen = {"find": [], "setup": [], "remove": []}
        self._patches(monkeypatch, seen)

        monkeypatch.setattr("src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
                            lambda provider: {
                                **{"bot_token": "tok-global-bot", "bot_username": "grape_bot",
                                   "webhook_path_b": False, "webhook_dialect": "github_web",
                                   "find_webhook": lambda tok, o, r, u: 999,
                                   "setup_webhook": lambda tok, o, r, u, **kw: 4787,
                                   "remove_webhook": lambda tok, o, r, hid: seen["remove"].append(hid),
                                   "db_token_field": "github_webhook_token",
                                   "db_bot_token_field": "bot_github_token",
                                   "setup_webhook_kwargs": lambda secret, wh, pb: {"webhook_secret": secret}},
                            })
        import src.domains.mgmt.user.db as mgmt_db
        monkeypatch.setattr(mgmt_db, "get_webhook_secret", lambda rk: "")

        from src.domains.mgmt.routes import repos as repos_mod

        rows = []
        monkeypatch.setattr(repos_mod, "audit_webhook_write",
                            lambda ev, detail, **kw: rows.append((ev, detail, kw)))

        out = self._call()
        assert out.get("hosted") is True, out
        assert seen["remove"] == [999], f"rebuild 必须删旧 hook：{seen}"
        creates = [d for _e, d, _k in rows if d.get("action") == "create"]
        assert creates, f"建 hook 必须有 create 留痕：{rows}"
        assert creates[-1]["reason"].endswith(":after_rebuild"), creates[-1]
        assert creates[-1]["reason"].startswith("create_new_repo"), creates[-1]

    def test_github_hook_uses_submitter_token_not_global_bot(self, monkeypatch):
        self._clean()
        seen = {"find": [], "setup": [], "remove": []}
        self._patches(monkeypatch, seen)

        out = self._call()

        assert out.get("hosted") is True, out
        assert seen["find"] == ["tok-submitter"], seen["find"]
        assert seen["setup"], seen
        token, kwargs = seen["setup"][0]
        assert token == "tok-submitter", f"建 hook 必须用提交者令牌，实际 {token}"
        assert token != "tok-global-bot"

        secret = kwargs.get("webhook_secret") or ""
        assert secret, "github_web 建 hook 必须带随机 webhook_secret"
        assert secret not in ("tok-submitter", "tok-global-bot"), "secret 绝不能复用令牌本身"

        row = self._row()
        assert row is not None, "托管成功必须落 managed_repos"
        assert row[0] == 4787
        assert row[1] == "", f"github_webhook_token 列应写空串（验签走 secret），实际 {row[1]!r}"
        from src.domains.mgmt.user.db import _decode_webhook_secret
        assert row[2] and row[2].count(":") == 2, f"落库必须是密文信封：{row[2]!r}"
        assert _decode_webhook_secret(row[2]) == secret, \
            "解密后必须与写到 hook 上的一致"

        self._clean()



class TestHostRepoGithubBehavior:

    REPO_KEY = "github:owner/ghhost4787"

    def _clean(self):
        from src.kernel.session_manager import db, db_lock

        with db_lock:
            c = db.cursor()
            for sql in ("DELETE FROM managed_repos WHERE repo_key=?",
                        "DELETE FROM user_repos WHERE repo_key=?"):
                try:
                    c.execute(sql, (self.REPO_KEY,))
                except Exception:
                    pass
            db.commit()

    def _drive(self, monkeypatch, seen):
        import types

        import src.domains.mgmt.routes.repos as repos_mod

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
        monkeypatch.setattr(
            repos_mod, "_try_github_bot_collaborator",
            lambda *a, **kw: {"bot_collaborator_needed": True, "bot_status": "ok"})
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
                return {"login": "owner"}
            return {"owner": {"login": "owner"}, "permissions": {"admin": True}}

        monkeypatch.setattr("src.domains.mgmt.user.repo_manager._github_req", _gh_req)

        def _find(token, owner, repo, url):
            seen["find"].append(token)
            return None

        def _setup(token, owner, repo, url, **kw):
            seen["setup"].append((token, kw))
            return 4787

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
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._dialect_of",
            lambda provider: "github_web")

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
        return repos_mod, fake_db

    def test_github_host_creates_hook_with_owner_token(self, monkeypatch):
        self._clean()
        seen = {"find": [], "setup": []}
        repos_mod, fake_db = self._drive(monkeypatch, seen)

        class _Body:
            full_name = "owner/ghhost4787"

        user = {"id": 7, "username": "u4787", "auth_type": "jwt"}
        out = repos_mod.host_repo(_Body(), user, provider="github")

        assert "托管" in out.get("message", ""), out
        assert seen["find"] == ["tok-user-oauth"], (
            f"查 hook 必须用所有者令牌，实际 {seen['find']}")
        assert seen["setup"], seen
        token, kwargs = seen["setup"][0]
        assert token == "tok-user-oauth", f"建 hook 必须用所有者令牌，实际 {token}"
        assert token != "tok-global-bot", "不得回落到全局机器人令牌"

        secret = kwargs.get("webhook_secret") or ""
        assert secret, "github_web 建 hook 必须带随机 webhook_secret"
        assert secret not in ("tok-user-oauth", "tok-global-bot")

        assert fake_db.added, "托管成功必须落 managed_repos"
        row = fake_db.added[-1]
        assert row.get("github_webhook_token", None) == "", (
            f"github_webhook_token 列应写空串（验签走 secret），实际 {row!r}")
        assert row.get("webhook_secret") == secret, "落库 secret 必须与建 hook 用的一致"
        assert row.get("webhook_id") == 4787
        assert "agent_identity" not in row, (
            f"github 托管不得向 managed_repos 传未知 agent_identity 列: {row!r}")

        self._clean()



class TestHostRepoReuseBehavior:

    REPO_KEY = "github:owner/ghreuse4787"

    def _clean(self):
        from src.kernel.session_manager import db, db_lock

        with db_lock:
            c = db.cursor()
            for sql in ("DELETE FROM managed_repos WHERE repo_key=?",
                        "DELETE FROM user_repos WHERE repo_key=?"):
                try:
                    c.execute(sql, (self.REPO_KEY,))
                except Exception:
                    pass
            db.commit()

    def _drive(self, monkeypatch, seen, *, stored_secret):
        import types

        import src.domains.mgmt.routes.repos as repos_mod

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
        monkeypatch.setattr(
            repos_mod, "_try_github_bot_collaborator",
            lambda *a, **kw: {"bot_collaborator_needed": True, "bot_status": "ok"})
        monkeypatch.setattr("src.api.session_store.ensure_default_agent_sessions",
                            lambda *a, **kw: None)
        monkeypatch.setattr("src.domains.runtime.onboarding.cleanup_stale_repo_data",
                            lambda *a, **kw: None)
        monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                            lambda: "https://grape.example.com")
        monkeypatch.setattr("src.domains.mgmt.user.db._rebuild_webhook_url_for_provider",
                            lambda url, provider: url + "/webhook/" + provider)
        monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_secret",
                            lambda *a, **kw: stored_secret)
        monkeypatch.setattr("src.domains.mgmt.user.db.clear_managed_repo_webhook_token",
                            lambda *a, **kw: seen["cleared"].append(a[0]) or True,
                            raising=False)

        def _gh_req(method, url, token, *a, **kw):
            if url.endswith("/user"):
                return {"login": "owner"}
            return {"owner": {"login": "owner"}, "permissions": {"admin": True}}

        monkeypatch.setattr("src.domains.mgmt.user.repo_manager._github_req", _gh_req)

        def _find(token, owner, repo, url):
            seen["find"].append(token)
            return 4787

        def _setup(token, owner, repo, url, **kw):
            seen["setup"].append((token, kw))
            return 4788

        cfg = {
            "bot_token": "tok-global-bot",
            "bot_username": "grape_bot",
            "webhook_path_b": False,
            "webhook_dialect": "github_web",
            "find_webhook": _find,
            "setup_webhook": _setup,
            "remove_webhook": lambda *a, **kw: seen["removed"].append(a[3]),
            "db_token_field": "github_webhook_token",
            "db_bot_token_field": "bot_github_token",
            "setup_webhook_kwargs": lambda secret, wh_token, path_b: (
                {"webhook_secret": secret} if path_b else {}),
        }
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
            lambda provider: cfg)
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._dialect_of",
            lambda provider: "github_web")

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
        return repos_mod, fake_db

    def _host(self, repos_mod):
        class _Body:
            full_name = "owner/ghreuse4787"

        return repos_mod.host_repo(
            _Body(), {"id": 7, "username": "u4787", "auth_type": "jwt"}, provider="github")

    def test_reuse_keeps_registered_secret_and_never_writes_token_column(self, monkeypatch):
        self._clean()
        seen = {"find": [], "setup": [], "removed": [], "cleared": []}
        repos_mod, fake_db = self._drive(
            monkeypatch, seen, stored_secret="S-registered-secret")

        out = self._host(repos_mod)

        assert "复用" in out.get("message", ""), out
        assert seen["removed"] == [], "库里已有密钥不该删旧 hook"
        assert seen["setup"] == [], "库里已有密钥不该重新建 hook"
        row = fake_db.added[-1]
        assert row.get("github_webhook_token") == "", (
            f"复用不得写平台令牌列，实际 {row!r}")
        assert row.get("webhook_secret") == "S-registered-secret", (
            "复用必须沿用已注册密钥，不得另生成")
        assert seen["cleared"] == [self.REPO_KEY], "必须显式清平台令牌列"

        self._clean()

    def test_reuse_without_registered_secret_rebuilds_with_random_secret(self, monkeypatch):
        self._clean()
        seen = {"find": [], "setup": [], "removed": [], "cleared": []}
        repos_mod, fake_db = self._drive(monkeypatch, seen, stored_secret="")

        out = self._host(repos_mod)

        assert "托管成功" in out.get("message", ""), out
        assert seen["removed"] == [4787], f"应删旧 hook 重建，实际 {seen['removed']}"
        assert seen["setup"], "删旧后必须重新建 hook"
        token, kwargs = seen["setup"][0]
        assert token == "tok-user-oauth"
        secret = kwargs.get("webhook_secret") or ""
        assert secret, "重建必须带随机密钥"
        row = fake_db.added[-1]
        assert row.get("github_webhook_token") == ""
        assert row.get("webhook_secret") == secret
        assert seen["cleared"] == [self.REPO_KEY]

        self._clean()



class TestRcBoundBotPrecheck:

    REPO_KEY = "github:owner/ghrc4787"

    def _clean(self):
        from src.kernel.session_manager import db, db_lock

        with db_lock:
            c = db.cursor()
            for sql in ("DELETE FROM managed_repos WHERE repo_key=?",
                        "DELETE FROM user_repos WHERE repo_key=?"):
                try:
                    c.execute(sql, (self.REPO_KEY,))
                except Exception:
                    pass
            db.commit()

    def _drive(self, monkeypatch, seen, *, user_token, bot_admin):
        import types

        import src.domains.mgmt.routes.repos as repos_mod

        monkeypatch.setattr(
            "src.domains.mgmt.auth.credential_resolver.resolve_credential_detailed",
            lambda *a, **kw: types.SimpleNamespace(
                ok=True, token="tok-rc-bot", source="rc", degraded=[], login="rc_bot"))
        monkeypatch.setattr(repos_mod, "get_user_token_for",
                            lambda *a, **kw: user_token)
        monkeypatch.setattr(repos_mod, "with_oauth_token",
                            lambda u, p, fn, *a, **kw: fn(user_token or "tok-rc-bot"))
        monkeypatch.setattr(repos_mod, "_repo_listable_providers",
                            lambda: ["github", "gitcode", "gitee", "gitlab"])
        monkeypatch.setattr(repos_mod, "_hosting_implemented_providers",
                            lambda: ["github", "gitcode", "gitee", "gitlab"])
        monkeypatch.setattr(repos_mod, "_host_status_marker",
                            lambda *a, **kw: (lambda *a, **kw: None))
        monkeypatch.setattr(repos_mod, "_bound_repo_bot_username",
                            lambda *a, **kw: "rc_bot")
        monkeypatch.setattr(
            repos_mod, "_try_github_bot_collaborator",
            lambda *a, **kw: {"bot_collaborator_needed": True, "bot_status": "ok"})
        monkeypatch.setattr("src.api.session_store.ensure_default_agent_sessions",
                            lambda *a, **kw: None)
        monkeypatch.setattr("src.domains.runtime.onboarding.cleanup_stale_repo_data",
                            lambda *a, **kw: None)
        monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                            lambda: "https://grape.example.com")
        monkeypatch.setattr("src.domains.mgmt.user.db._rebuild_webhook_url_for_provider",
                            lambda url, provider: url + "/webhook/" + provider)

        seen["pre"] = []

        def _gh_req(method, url, token, *a, **kw):
            seen["pre"].append(token)
            _is_bot = token == "tok-rc-bot"
            _login = "rc_bot" if _is_bot else "owner"
            if url.endswith("/user"):
                return {"login": _login}
            _perms = {"admin": True} if (bot_admin and _is_bot) else (
                {"admin": True} if not _is_bot else {"push": True, "admin": False})
            return {"owner": {"login": "owner"}, "permissions": _perms}

        monkeypatch.setattr("src.domains.mgmt.user.repo_manager._github_req", _gh_req)

        def _find(token, owner, repo, url):
            seen["find"].append(token)
            return None

        def _setup(token, owner, repo, url, **kw):
            seen["setup"].append((token, kw))
            return 4790

        cfg = {
            "bot_token": "tok-rc-bot",
            "bot_username": "rc_bot",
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
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager._dialect_of",
            lambda provider: "github_web")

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
        return repos_mod, fake_db

    def _host(self, repos_mod):
        class _Body:
            full_name = "owner/ghrc4787"

        return repos_mod.host_repo(
            _Body(), {"id": 7, "username": "u4787", "auth_type": "jwt"}, provider="github")

    def test_rc_bot_without_admin_hosts_with_user_owner_token(self, monkeypatch):
        self._clean()
        seen = {"find": [], "setup": []}
        repos_mod, fake_db = self._drive(
            monkeypatch, seen, user_token="tok-user-owner", bot_admin=False)

        out = self._host(repos_mod)

        assert "托管" in out.get("message", ""), out
        assert "tok-user-owner" in seen["pre"], seen["pre"]
        assert set(seen["pre"]) - {"tok-rc-bot"} == {"tok-user-owner"}, seen["pre"]
        assert seen["setup"][0][0] == "tok-user-owner", seen["setup"]
        assert fake_db.added and fake_db.added[-1].get("github_webhook_token") == ""

        self._clean()

    def test_rc_without_user_token_keeps_bot_token_for_precheck(self, monkeypatch):
        self._clean()
        seen = {"find": [], "setup": []}
        repos_mod, fake_db = self._drive(
            monkeypatch, seen, user_token="", bot_admin=True)

        out = self._host(repos_mod)

        assert "托管" in out.get("message", ""), out
        assert seen["pre"] and set(seen["pre"]) == {"tok-rc-bot"}, (
            f"无显式令牌时应回落 rc 令牌，实际 {seen['pre']}")
        assert seen["setup"][0][0] == "tok-rc-bot", seen["setup"]

        self._clean()
