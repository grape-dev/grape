import os
import sys

SRC = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, SRC)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(SRC, "data", "test_sessions.db"))

from src.kernel import repo_key as rk


class TestValidateOwnerRepo:
    def test_empty_repo_is_invalid(self):
        assert rk.validate_owner_repo("qq_44826240", "") == rk.REPO_IDENTITY_ERR_INVALID
        assert rk.validate_owner_repo("", "eos-cloud-album") == rk.REPO_IDENTITY_ERR_INVALID

    def test_bot_owner_is_rejected(self):
        assert (rk.validate_owner_repo("grape_dev_bot", "eos-cloud-album",
                                       ["grape_dev_bot", "grape_bot"])
                == rk.REPO_IDENTITY_ERR_OWNER_IS_BOT)

    def test_user_login_as_owner_is_syntactically_ok_but_not_bot(self):
        assert rk.validate_owner_repo("XOcto", "eos-cloud-album", ["grape_dev_bot"]) == ""

    def test_owner_or_repo_with_slash_is_invalid(self):
        assert rk.validate_owner_repo("a/b", "c") == rk.REPO_IDENTITY_ERR_INVALID
        assert rk.validate_owner_repo("a", "b/c") == rk.REPO_IDENTITY_ERR_INVALID

    def test_dot_segments_are_invalid(self):
        assert rk.validate_owner_repo(".", "repo") == rk.REPO_IDENTITY_ERR_INVALID
        assert rk.validate_owner_repo("owner", "..") == rk.REPO_IDENTITY_ERR_INVALID

    def test_reserved_owner_segments_are_rejected(self):
        for reserved in ("repos", "issues", "pulls", "api", "v5", "user",
                         "orgs", "search", "commits", "branches",
                         "milestones", "projects"):
            assert (rk.validate_owner_repo(reserved, "get")
                    == rk.REPO_IDENTITY_ERR_OWNER_RESERVED), reserved
        assert (rk.validate_owner_repo("Pulls", "get")
                == rk.REPO_IDENTITY_ERR_OWNER_RESERVED)

    def test_reserved_word_only_applies_to_owner(self):
        assert rk.validate_owner_repo("real-owner", "get") == ""
        assert rk.validate_owner_repo("real-owner", "pulls") == ""

    def test_gitlab_namespace_owner_not_regressed(self):
        import json
        from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache
        from src.kernel.session_manager import db, db_lock
        raw = {
            "name": "GitLab Corp", "dialect": "gitlab",
            "host": "gitlab.corp.example.com", "webhook_path": "/webhook/gitlab-corp",
            "event_header": "X-Gitlab-Event",
            "api_base": "https://gitlab.corp.example.com/api/v4",
            "api_auth": "private_token", "webhook_verify": "token_compare",
            "clone_auth": "oauth2", "webhook_dialect": "gitlab_v4",
            "download_base": "https://gitlab.corp.example.com",
        }
        with db_lock:
            _prev = db.cursor().execute(
                "SELECT value FROM meta WHERE key='vcs_providers_config'").fetchone()
            db.cursor().execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('vcs_providers_config', ?)",
                (json.dumps({"gitlab-corp": raw}),))
            db.commit()
        invalidate_platform_card_cache()
        try:
            assert rk.validate_owner_repo("grp/sub", "proj", provider="gitlab-corp") == ""
        finally:
            with db_lock:
                if _prev is not None:
                    db.cursor().execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES "
                        "('vcs_providers_config', ?)", (_prev[0],))
                else:
                    db.cursor().execute(
                        "DELETE FROM meta WHERE key='vcs_providers_config'")
                db.commit()
            invalidate_platform_card_cache()


class TestResolveRepoIdentity:
    def test_repository_is_authoritative_over_login_account(self):
        res = rk.resolve_repo_identity("qq_44826240/eos-cloud-album", "gitcode:alice/eos-cloud-album")
        assert (res["full_name"], res["owner"], res["name"]) == (
            "qq_44826240/eos-cloud-album", "qq_44826240", "eos-cloud-album")
        assert res["source"] == rk.REPO_IDENTITY_SOURCE_INVOKED
        assert res["error"] == ""

    def test_fallback_to_repo_key_marks_source(self):
        res = rk.resolve_repo_identity("", "gitcode:qq_44826240/eos-cloud-album")
        assert res["full_name"] == "qq_44826240/eos-cloud-album"
        assert res["source"] == rk.REPO_IDENTITY_SOURCE_FALLBACK
        assert res["error"] == ""

    def test_empty_repo_from_identity_is_invalid(self):
        res = rk.resolve_repo_identity("XOcto", "gitcode:alice/eos-cloud-album")
        assert res["error"] == ""
        assert res["full_name"] == "alice/eos-cloud-album"
        assert res["owner"] != "XOcto"

    def test_bot_owner_error_surfaces(self):
        res = rk.resolve_repo_identity("grape_dev_bot/eos-cloud-album", "",
                                       bot_accounts=["grape_dev_bot"])
        assert res["error"] == rk.REPO_IDENTITY_ERR_OWNER_IS_BOT

    def test_no_context_is_not_an_invalid_error(self):
        for repo, key in (("", ""), ("", "chat:1"), ("chat:1", "chat:1")):
            assert rk.resolve_repo_identity(repo, key)["error"] == ""


class TestRepoIdentitySource:
    def test_invoked_and_fallback(self):
        assert rk.repo_identity_source("qq/eos", "") == rk.REPO_IDENTITY_SOURCE_INVOKED
        assert rk.repo_identity_source("", "gitcode:qq/eos") == rk.REPO_IDENTITY_SOURCE_FALLBACK
        assert rk.repo_identity_source("", "chat:1") == ""
        assert rk.repo_identity_source("", "") == ""

    def test_source_matches_identity_when_repository_is_malformed(self):
        full, owner, name = rk.derive_repo_identity("owner/", "gitcode:a/b")
        assert (full, owner, name) == ("a/b", "a", "b")
        assert rk.repo_identity_source("owner/", "gitcode:a/b") == rk.REPO_IDENTITY_SOURCE_FALLBACK
        assert rk.derive_repo_identity("owner/", "") == ("", "", "")
        assert rk.repo_identity_source("owner/", "") == ""

    def test_source_and_identity_come_from_one_resolution(self):
        cases = [("owner/", "gitcode:a/b"), ("owner/", ""), ("", "gitcode:a/b"),
                 ("qq/eos", "gitcode:a/b"), ("", ""), ("", "chat:1"), ("chat:1", "chat:1")]
        for repository, repo_key in cases:
            full, _, _ = rk.derive_repo_identity(repository, repo_key)
            source = rk.repo_identity_source(repository, repo_key)
            assert bool(full) == bool(source), (repository, repo_key, full, source)


class TestSubgroupIdentity:

    def test_gitlab_subgroup_owner_keeps_full_path(self):
        full, owner, name = rk.derive_repo_identity("", "gitlab:grp/sub/proj")
        assert (full, owner, name) == ("grp/sub/proj", "grp/sub", "proj")
        res = rk.resolve_repo_identity("grp/sub/proj", "gitlab:grp/sub/proj")
        assert (res["full_name"], res["owner"], res["name"]) == (
            "grp/sub/proj", "grp/sub", "proj")
        assert res["source"] == rk.REPO_IDENTITY_SOURCE_INVOKED

    def test_non_namespace_provider_keeps_first_slash_split(self):
        assert rk.derive_repo_identity("acme-org/demo-portal", "gitcode:x/y") == (
            "acme-org/demo-portal", "acme-org", "demo-portal")


class TestSingleIdentityImplementation:

    def test_all_views_delegate_to_one_resolver(self):
        import inspect
        for fn in (rk.derive_repo_identity, rk.repo_identity_source, rk.resolve_repo_identity):
            assert "_resolve_identity(" in inspect.getsource(fn), fn.__name__

    def test_no_second_owner_name_split_in_identity_views(self):
        import inspect
        for fn in (rk.repo_identity_source, rk.resolve_repo_identity):
            body = inspect.getsource(fn)
            assert 'partition("/")' not in body, fn.__name__
            assert "validate_owner_repo(" not in body, fn.__name__


class TestTakeoverUsesSharedDerivation:

    def test_takeover_bundle_derives_repo_identity(self):
        import inspect
        from src.domains.runtime.engine import takeover
        src = inspect.getsource(takeover.build_bundle)
        assert "derive_repo_identity" in src
        assert 'repo_key.split(":", 1)[-1].split("/")[0]' not in src
        assert 'repo_key.split("/")[-1]' not in src


class TestRepoIdentityAttributionIsExplicit:

    def test_ident_token_carries_identity(self):
        from src.api import git_repo_api as g
        tok = g._IdentToken("tk_abc", "gitcode:acme-org/demo-portal")
        assert tok == "tk_abc"
        assert g._ident_of(tok) == "gitcode:acme-org/demo-portal"
        assert g._ident_of("tk_abc") == ""
        assert g._ident_of(str(tok)) == ""

    def test_no_process_wide_ident_contextvar(self):
        from src.api import git_repo_api as g
        assert not hasattr(g, "_REPO_IDENT_VAR")


class TestRepoTokenOutboundValidation:

    def _token_call(self, owner, repo, bot_names):
        from unittest.mock import patch
        from fastapi import HTTPException
        from src.api import git_repo_api as g

        with patch.object(g, "_bot_account_usernames", return_value=bot_names):
            try:
                g._repo_token(owner, repo, {"auth_type": "api_key"}, "gitcode")
                return None
            except HTTPException as e:
                return e

    def test_empty_repo_rejected_400(self):
        e = self._token_call("qq_44826240", "", ["grape_dev_bot"])
        assert e is not None and e.status_code == 400
        assert e.detail.get("error_code") == rk.REPO_IDENTITY_ERR_INVALID

    def test_bot_owner_rejected_400(self):
        e = self._token_call("grape_dev_bot", "eos-cloud-album", ["grape_dev_bot"])
        assert e is not None and e.status_code == 400
        assert e.detail.get("error_code") == rk.REPO_IDENTITY_ERR_OWNER_IS_BOT

    def test_valid_identity_passes_validation(self):
        e = self._token_call("qq_44826240", "eos-cloud-album", ["grape_dev_bot"])
        assert e is not None
        assert e.status_code in (403, 424), e.status_code
        detail = e.detail if isinstance(e.detail, dict) else {}
        assert detail.get("error_code") not in (
            rk.REPO_IDENTITY_ERR_INVALID, rk.REPO_IDENTITY_ERR_OWNER_IS_BOT)

    def test_reserved_owner_rejected_400(self):
        e = self._token_call("pulls", "get", ["grape_dev_bot"])
        assert e is not None and e.status_code == 400
        assert isinstance(e.detail, dict)
        assert e.detail.get("error_code") == rk.REPO_IDENTITY_ERR_OWNER_RESERVED


class TestPullsPathIdentityEndpoints:

    def _client(self, monkeypatch):
        from fastapi.testclient import TestClient
        from src.api.deps import get_current_user_or_api_key
        from src.api.main import app
        from src.api import git_repo_api as g
        monkeypatch.setattr(g, "_bot_account_usernames", lambda *a, **k: [])
        app.dependency_overrides[get_current_user_or_api_key] = lambda: {
            "id": 1, "username": "u", "auth_type": "session_token",
            "agent_type": "coding", "user_id": 0, "repo_key": "gitcode:o/r"}
        return TestClient(app), app

    def test_ghost_pulls_get_path_400_zero_upstream(self, monkeypatch):
        from src.api import git_repo_api as g
        calls = []
        monkeypatch.setattr(g, "_vcs_req", lambda *a, **k: calls.append(a) or {})
        client, app = self._client(monkeypatch)
        try:
            r = client.get("/api/git-repo/pulls/get")
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 400
        assert r.json()["detail"]["error_code"] == rk.REPO_IDENTITY_ERR_OWNER_RESERVED
        assert calls == [], f"ghost path must not reach upstream: {calls}"

    def test_pulls_get_route_binds_owner_repo_number(self, monkeypatch):
        from src.api import git_repo_api as g
        calls = []

        def _fake_req(provider, method, url, token, body=None):
            calls.append((provider, url))
            return {"number": 17, "changed_files": 1, "additions": 2, "deletions": 0}

        monkeypatch.setattr(g, "_repo_token", lambda *a, **k: "tok")
        monkeypatch.setattr(g, "_vcs_req", _fake_req)
        client, app = self._client(monkeypatch)
        try:
            r = client.get("/api/git-repo/o/r/pulls/17")
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 200, r.text
        assert any("/repos/o/r/pulls/17" in url for _, url in calls), calls

    def test_pulls_get_route_template_match(self):
        from src.api import git_repo_api as g
        scope = {"type": "http", "path": "/api/git-repo/o/r/pulls/17",
                 "method": "GET", "root_path": "", "headers": [],
                 "query_string": b""}
        matched = [str(getattr(r, "path", "")) for r in g.router.routes
                   if r.matches(scope)[0].name == "FULL"]
        assert "/api/git-repo/{owner}/{repo}/pulls/{number}" in matched


class TestGitRepoPathGuard:
    def test_double_slash_path_guarded_400(self):
        from src.api.middleware import _git_repo_identity_guard
        bad = _git_repo_identity_guard("/api/git-repo/grape_dev_bot//issues/63/comments")
        assert bad is not None
        assert bad["error_code"] == rk.REPO_IDENTITY_ERR_INVALID

    def test_normal_and_namespace_paths_pass(self):
        from src.api.middleware import _git_repo_identity_guard
        assert _git_repo_identity_guard("/api/git-repo/qq/eos/issues/63") is None
        assert _git_repo_identity_guard("/api/git-repo/grp/sub/proj/-/issues/1") is None
        assert _git_repo_identity_guard("/api/issues/1") is None


class TestRepoNotFoundBreaker:
    def test_trips_after_threshold_and_opens(self):
        from src.api import git_repo_api as g
        g._repo_404_state.clear()
        ident = "gitcode:grape_dev_bot/eos-cloud-album"
        for _ in range(g._REPO_404_BREAKER_THRESHOLD):
            g._repo_404_note(ident, "https://api.gitcode.com/api/v5/repos/grape_dev_bot/eos-cloud-album/issues/63")
        assert g._repo_404_breaker_open(ident) is True
        g._repo_404_state.clear()


class TestDirectExecutorRootCause:
    def test_no_exec_account_override(self):
        import inspect
        from src.domains.runtime.engine import direct_executor
        src = inspect.getsource(direct_executor._execute_agent_inner)
        assert "derive_repo_identity" in src
        assert "exec_account or repository" not in src
        assert "split_owner_repo as _sor_env" not in src
        assert "REPO_IDENTITY_SOURCE" in src
