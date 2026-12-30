
from src.domains.mgmt.user import hosting_repair as HR
import uuid

import pytest

from src.kernel.session_manager import db, db_lock


def _new_repo():
    suffix = uuid.uuid4().hex[:8]
    return f"i5464rehost{suffix}", f"gitcode:i5464rehost/{suffix}"


def _cleanup(repo_key: str):
    from src.domains.insight import public as insight_public
    for cred_type in ("bot", "webhook"):
        try:
            insight_public.delete_repo_credential_value(repo_key, cred_type)
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(
                "test cleanup: delete %s %s failed: %s", repo_key, cred_type, e)
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (repo_key,))
        db.commit()


class TestUnbindPurgesRepoCredentials:

    def test_remove_managed_repo_purges_bot_and_webhook_credentials(self):
        from src.domains.mgmt.user.db import (
            add_managed_repo, get_repo_credential_value, managed_repo_exists,
            remove_managed_repo,
        )
        _, repo_key = _new_repo()
        try:
            add_managed_repo(repo_key, "i5464rehost", "repo", webhook_id=0,
                             bot_gitcode_token="stale-bot-token",
                             gitcode_webhook_token="stale-webhook-token")
            assert get_repo_credential_value(repo_key, "bot") == "stale-bot-token"
            assert get_repo_credential_value(repo_key, "webhook") == "stale-webhook-token"

            removed = remove_managed_repo(repo_key)
            assert removed is not None
            assert managed_repo_exists(repo_key) is False
            assert get_repo_credential_value(repo_key, "bot") == ""
            assert get_repo_credential_value(repo_key, "webhook") == ""
        finally:
            _cleanup(repo_key)

    def test_rehost_after_unbind_does_not_reuse_stale_repo_bot_credential(self):
        from src.domains.mgmt.user.db import (
            add_managed_repo, get_repo_credential_value, repo_has_bot_credential,
            remove_managed_repo,
        )
        _, repo_key = _new_repo()
        try:
            add_managed_repo(repo_key, "i5464rehost", "repo", webhook_id=0,
                             bot_gitcode_token="stale-bot-token")
            assert repo_has_bot_credential(repo_key) is True
            remove_managed_repo(repo_key)
            assert repo_has_bot_credential(repo_key) is False
            assert get_repo_credential_value(repo_key, "bot") == ""
        finally:
            _cleanup(repo_key)


class TestRemoveRouteRemoteCleanup:

    def test_remove_route_deletes_webhook_and_purges_credentials(self, monkeypatch):
        from src.domains.mgmt.routes import repos as repos_mod
        from src.domains.mgmt.routes.repos import RepoAction
        from src.domains.mgmt.user import repo_manager
        from src.domains.mgmt.user.db import (
            add_managed_repo, get_repo_credential_value, managed_repo_exists,
        )
        import src.kernel.repo_cleanup as repo_cleanup

        _, repo_key = _new_repo()
        owner, repo_name = repo_key.split(":", 1)[1].split("/", 1)
        add_managed_repo(repo_key, owner, repo_name, webhook_id=987,
                         bot_gitcode_token="repo-bot-token")
        removed_ids = []

        def _remove_webhook(token, o, r, webhook_id):
            removed_ids.append((token, webhook_id))
            return True

        monkeypatch.setattr(repos_mod, "_check_unmanage_vcs_permission",
                            lambda *a, **k: None)
        monkeypatch.setattr(repos_mod, "get_user_token_for", lambda *a, **k: "owner-token")
        monkeypatch.setattr("src.domains.mgmt.user.db.get_global_bot_token_for",
                            lambda provider: "")
        monkeypatch.setattr(repo_manager, "get_hosting_provider_config",
                            lambda provider: {"remove_webhook": _remove_webhook})
        monkeypatch.setattr(repo_manager, "resolve_bot_username", lambda provider: "")
        monkeypatch.setattr(repo_manager, "get_collaborator_funcs",
                            lambda provider: (None, None))
        monkeypatch.setattr(repo_cleanup, "cascade_cleanup_repo_data",
                            lambda *a, **k: {"tables": 0})

        try:
            result = repos_mod.remove_managed_repo(
                RepoAction(full_name=f"{owner}/{repo_name}", repo_key=repo_key),
                {"id": 999, "username": "unbind-user"})
            assert "已移除仓库" in result["message"]
            assert removed_ids and removed_ids[0][1] == 987
            assert managed_repo_exists(repo_key) is False
            assert get_repo_credential_value(repo_key, "bot") == ""
        finally:
            _cleanup(repo_key)


class TestExistingWebhookSelfHeal:

    @pytest.mark.parametrize("stored_secret, owner_mode, expected", [
        ("", True, "rebuild"),
        ("known-secret", True, "reuse"),
        ("stale-secret", False, "reuse"),
        ("", False, "rebuild"),
    ])
    def test_decision(self, stored_secret, owner_mode, expected):
        from src.domains.mgmt.user import repo_manager as _rm

        out = _rm.resolve_webhook_reuse(
            {"remove_webhook": lambda *a, **kw: True},
            "github:o/r", 9, owner_mode,
            stored_secret=stored_secret, remove_args=("tok", "o", "r"))
        assert out["action"] == expected



class TestRepairHostUnbindResidue:

    def test_repair_host_rebuilds_residual_webhook_without_stored_secret(self, monkeypatch):
        from src.domains.mgmt.routes import repos as repos_mod
        from src.domains.mgmt.user import repo_manager
        from src.domains.mgmt.user.db import add_managed_repo, managed_repo_exists

        owner, repo_name = "i5464repair", "repo"
        repo_key = f"gitcode:{owner}/{repo_name}"
        add_managed_repo(repo_key, owner, repo_name, webhook_id=321)
        calls = {"find": 0, "remove": 0, "setup": 0}
        state = {"created": False}

        def _find(token, o, r, url):
            calls["find"] += 1
            return 654 if state["created"] else 321

        def _remove(token, o, r, hid):
            calls["remove"] += 1
            assert hid == 321
            return True

        def _setup(token, o, r, url, **kwargs):
            calls["setup"] += 1
            state["created"] = True
            return 654

        monkeypatch.setattr(repos_mod, "get_user_token_for", lambda *a, **k: "owner-token")
        monkeypatch.setattr(repos_mod, "_claim_allowed", lambda *a, **k: True)
        monkeypatch.setattr(HR, "can_repair_hosting", lambda *a, **k: {
            "allowed": True, "allowed_actions": ["repair"],
            "reason_code": "HOST_SELF", "retryable": False,
            "required_action": ""})
        monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
        monkeypatch.setattr("src.api.deps.check_repo_write_access", lambda *a, **k: None)
        monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                            lambda: "https://grape.example.com/webhook/gitcode")
        monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_secret", lambda rk: "")
        monkeypatch.setattr(repo_manager, "get_hosting_provider_config", lambda provider: {
            "bot_token": "",
            "bot_username": "",
            "find_webhook": _find,
            "remove_webhook": _remove,
            "setup_webhook": _setup,
            "setup_webhook_kwargs": lambda secret, wh_token, use_b: {"webhook_secret": secret},
            "db_token_field": "gitcode_webhook_token",
            "db_bot_token_field": "bot_gitcode_token",
            "webhook_dialect": "gitee_v5",
        })
        try:
            result = repos_mod.repair_host(owner, repo_name, "gitcode",
                                           {"id": 999, "username": "repair-user"})
            assert result["status"] == "ok"
            assert result["webhook_id"] == 654
            assert calls == {"find": 2, "remove": 1, "setup": 1}
            assert managed_repo_exists(repo_key) is True
        finally:
            _cleanup(repo_key)


class TestHostFailureErrorLayering:

    def test_permission_failure_is_403_actionable(self):
        from src.domains.mgmt.routes import repos
        err = RuntimeError(
            "GitCode API POST https://gitcode.com/api/v5/repos/o/r/hooks failed (403): forbidden")
        code = repos._classify_host_error(err)
        assert code == "permission_denied"
        exc = repos._host_failure_exception("host_setup", err, code)
        assert exc.status_code == 403
        detail = exc.detail
        assert detail["error_code"] == "PERMISSION_DENIED"
        assert detail["retryable"] is False
        assert "权限" in detail["message"]
        assert "所有者" in detail["message"]
        assert "暂时不可用" not in detail["message"]
        assert "重试" in detail["retry_hint"]

    def test_transient_failure_is_502_retryable(self):
        from src.domains.mgmt.routes import repos
        err = RuntimeError("timeout while connecting to upstream")
        code = repos._classify_host_error(err)
        assert code == "upstream_unavailable"
        exc = repos._host_failure_exception("host_setup", err, code)
        assert exc.status_code == 502
        detail = exc.detail
        assert detail["retryable"] is True
        assert "暂时不可用" in detail["message"]
        assert "权限" not in detail["message"]

    def test_github_hook_permission_is_403_not_mixed_502(self):
        from src.domains.mgmt.routes import repos
        err = RuntimeError(
            'GitHub API POST https://api.github.com/repos/o/r/hooks failed (404): '
            '{"message":"Not Found"}')
        code = repos._classify_host_failure(err, "github_web")
        assert code == "webhook_permission_denied"
        exc = repos._host_failure_exception("github_host", err, code)
        assert exc.status_code == 403
        assert exc.detail["retryable"] is False
        assert "管理员" in exc.detail["message"]

class TestFailClosedUnbind:

    def test_credential_cleanup_failure_keeps_managed_row(self, monkeypatch):
        from src.domains.mgmt.user import db as user_db
        from src.domains.mgmt.user.db import (
            add_managed_repo, managed_repo_exists, remove_managed_repo,
            RepoCredentialCleanupError,
        )
        from src.domains.insight import public as insight_public

        _, repo_key = _new_repo()
        add_managed_repo(repo_key, "i5464rehost", "repo", webhook_id=0,
                         bot_gitcode_token="stale-bot-token")

        def _boom(repo_key, cred_type):
            raise RuntimeError("insight db unavailable")

        monkeypatch.setattr(insight_public, "delete_repo_credentials", _boom)
        try:
            with pytest.raises(RepoCredentialCleanupError):
                remove_managed_repo(repo_key)
            assert managed_repo_exists(repo_key) is True
        finally:
            monkeypatch.undo()
            _cleanup(repo_key)

    def test_remove_route_maps_cleanup_failure_to_502(self, monkeypatch):
        from fastapi import HTTPException
        from src.domains.mgmt.routes import repos as repos_mod
        from src.domains.mgmt.routes.repos import RepoAction
        from src.domains.mgmt.user import repo_manager
        from src.domains.mgmt.user.db import add_managed_repo, managed_repo_exists
        import src.kernel.repo_cleanup as repo_cleanup

        _, repo_key = _new_repo()
        owner, repo_name = repo_key.split(":", 1)[1].split("/", 1)
        add_managed_repo(repo_key, owner, repo_name, webhook_id=0)
        monkeypatch.setattr(repos_mod, "_check_unmanage_vcs_permission", lambda *a, **k: None)
        monkeypatch.setattr(repos_mod, "get_user_token_for", lambda *a, **k: "owner-token")
        monkeypatch.setattr("src.domains.mgmt.user.db.get_global_bot_token_for", lambda provider: "")
        monkeypatch.setattr(repo_manager, "get_hosting_provider_config",
                            lambda provider: {"remove_webhook": lambda *a, **k: True})
        monkeypatch.setattr(repo_manager, "resolve_bot_username", lambda provider: "")
        monkeypatch.setattr(repo_manager, "get_collaborator_funcs", lambda provider: (None, None))
        monkeypatch.setattr(repo_cleanup, "cascade_cleanup_repo_data", lambda *a, **k: {"tables": 0})
        monkeypatch.setattr("src.domains.insight.public.delete_repo_credentials",
                            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("insight down")))
        try:
            with pytest.raises(HTTPException) as ei:
                repos_mod.remove_managed_repo(
                    RepoAction(full_name=f"{owner}/{repo_name}", repo_key=repo_key),
                    {"id": 999, "username": "unbind-user"})
            assert ei.value.status_code == 502
            assert ei.value.detail["error_code"] == "UNBIND_CREDENTIAL_CLEANUP_FAILED"
            assert ei.value.detail["retryable"] is True
            assert managed_repo_exists(repo_key) is True
        finally:
            monkeypatch.undo()
            _cleanup(repo_key)


class TestUnbindWebhookErrorLayering:

    def _run(self, monkeypatch, fail_tokens, codes=None):
        from fastapi import HTTPException
        from src.domains.mgmt.routes import repos as repos_mod
        from src.domains.mgmt.routes.repos import RepoAction
        from src.domains.mgmt.user import repo_manager
        from src.domains.mgmt.user.db import add_managed_repo
        import src.kernel.repo_cleanup as repo_cleanup

        _, repo_key = _new_repo()
        owner, repo_name = repo_key.split(":", 1)[1].split("/", 1)
        add_managed_repo(repo_key, owner, repo_name, webhook_id=501)
        calls = []
        self.audit = []
        monkeypatch.setattr(repos_mod, "log_audit",
                            lambda ev, **k: self.audit.append((ev, k.get("detail") or {})))

        def _remove_webhook(token, o, r, webhook_id):
            calls.append(token)
            if token in fail_tokens:
                code = (codes or {}).get(token, 403)
                raise RuntimeError(f"GitCode API DELETE .../hooks failed ({code}): boom")
            return True

        monkeypatch.setattr(repos_mod, "_check_unmanage_vcs_permission", lambda *a, **k: None)
        monkeypatch.setattr(repos_mod, "get_user_token_for", lambda *a, **k: "owner-token")
        monkeypatch.setattr("src.domains.mgmt.user.db.get_global_bot_token_for",
                            lambda provider: "global-bot-token")
        monkeypatch.setattr(repo_manager, "get_hosting_provider_config",
                            lambda provider: {"remove_webhook": _remove_webhook})
        monkeypatch.setattr(repo_manager, "resolve_bot_username", lambda provider: "grape_bot")
        monkeypatch.setattr(repo_manager, "get_collaborator_funcs", lambda provider: (None, None))
        monkeypatch.setattr(repo_cleanup, "cascade_cleanup_repo_data", lambda *a, **k: {"tables": 0})
        try:
            return repos_mod.remove_managed_repo(
                RepoAction(full_name=f"{owner}/{repo_name}", repo_key=repo_key),
                {"id": 999, "username": "unbind-user"}), repo_key, calls, None
        except Exception as e:
            return None, repo_key, calls, e

    def test_all_tokens_403_is_non_retryable_403(self, monkeypatch):
        from fastapi import HTTPException

        result, repo_key, calls, exc = self._run(
            monkeypatch, fail_tokens={"owner-token", "global-bot-token"})
        try:
            assert result is None
            assert isinstance(exc, HTTPException)
            assert exc.status_code == 403
            assert exc.detail["error_code"] == "PERMISSION_DENIED"
            assert exc.detail["retryable"] is False
            assert set(calls) >= {"owner-token", "global-bot-token"}
        finally:
            _cleanup(repo_key)

    def test_second_token_succeeds(self, monkeypatch):
        result, repo_key, calls, exc = self._run(monkeypatch, fail_tokens={"owner-token"})
        try:
            assert result is not None and "已移除仓库" in result["message"]
            assert calls[0] == "owner-token" and "global-bot-token" in calls
        finally:
            _cleanup(repo_key)


    def test_success_writes_unmanage_audit(self, monkeypatch):
        result, repo_key, calls, exc = self._run(monkeypatch, fail_tokens=set())
        try:
            assert exc is None and result
            assert self.audit, "解绑成功必须落审计"
            ev, detail = self.audit[0]
            assert ev == "repos_unmanage"
            assert detail["result"] == "ok"
            assert detail["credentials"] == ["bot", "webhook"]
            assert detail["repo_key"] == repo_key and detail["webhook_id"] == 501
        finally:
            _cleanup(repo_key)

    def test_mixed_candidate_codes_fall_back_to_retryable_502(self, monkeypatch):
        from fastapi import HTTPException
        result, repo_key, calls, exc = self._run(
            monkeypatch, fail_tokens={"owner-token", "global-bot-token"},
            codes={"owner-token": 500, "global-bot-token": 403})
        try:
            assert result is None
            assert isinstance(exc, HTTPException) and exc.status_code == 502
            assert exc.detail["retryable"] is True
            assert "owner-token" in calls and "global-bot-token" in calls
            assert self.audit and self.audit[0][1]["result"] == "remote_webhook_failed"
        finally:
            _cleanup(repo_key)

    def test_cleanup_failure_writes_audit(self, monkeypatch):
        from fastapi import HTTPException
        import src.domains.mgmt.user.db as user_db
        from src.domains.mgmt.user.db import RepoCredentialCleanupError

        _, repo_key = _new_repo()
        owner, repo_name = repo_key.split(":", 1)[1].split("/", 1)
        user_db.add_managed_repo(repo_key, owner, repo_name, webhook_id=0)
        seen = []
        monkeypatch.setattr("src.domains.mgmt.routes.repos.log_audit",
                            lambda ev, **k: seen.append((ev, k.get("detail") or {})))
        monkeypatch.setattr("src.domains.mgmt.routes.repos._check_unmanage_vcs_permission",
                            lambda *a, **k: None)
        monkeypatch.setattr("src.domains.mgmt.routes.repos.get_user_token_for",
                            lambda *a, **k: "")
        monkeypatch.setattr("src.domains.mgmt.user.db.get_global_bot_token_for", lambda p: "")
        monkeypatch.setattr("src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
                            lambda p: {"remove_webhook": lambda *a: True})
        monkeypatch.setattr("src.domains.mgmt.user.repo_manager.resolve_bot_username", lambda p: "")
        monkeypatch.setattr("src.domains.mgmt.user.repo_manager.get_collaborator_funcs", lambda p: (None, None))
        monkeypatch.setattr("src.domains.mgmt.user.db.get_repo_credential_value", lambda *a, **k: "")
        monkeypatch.setattr("src.domains.mgmt.repo_key_resolve.resolve_repo_key", lambda k, provider="": (repo_key, []))
        monkeypatch.setattr(user_db, "remove_managed_repo",
                            lambda *a, **k: (_ for _ in ()).throw(RepoCredentialCleanupError("db boom")))
        try:
            from src.domains.mgmt.routes.repos import RepoAction
            import src.domains.mgmt.routes.repos as repos_mod
            try:
                repos_mod.remove_managed_repo(
                    RepoAction(full_name=f"{owner}/{repo_name}", repo_key=repo_key),
                    {"id": 999, "username": "u"})
                raise AssertionError("应当 502")
            except HTTPException as e:
                assert e.status_code == 502
            assert seen and seen[0][0] == "repos_unmanage"
            assert seen[0][1]["result"] == "credential_cleanup_failed"
        finally:
            _cleanup(repo_key)


    def test_managed_row_delete_failure_is_502_not_404(self, monkeypatch):
        from fastapi import HTTPException
        import src.domains.mgmt.user.db as user_db
        from src.domains.mgmt.user.db import RepoManagedRowDeleteError

        _, repo_key = _new_repo()
        owner, repo_name = repo_key.split(":", 1)[1].split("/", 1)
        user_db.add_managed_repo(repo_key, owner, repo_name, webhook_id=0)
        seen = []
        monkeypatch.setattr("src.domains.mgmt.routes.repos.log_audit",
                            lambda ev, **k: seen.append((ev, k.get("detail") or {})))
        monkeypatch.setattr("src.domains.mgmt.routes.repos._check_unmanage_vcs_permission",
                            lambda *a, **k: None)
        monkeypatch.setattr("src.domains.mgmt.routes.repos.get_user_token_for", lambda *a, **k: "")
        monkeypatch.setattr("src.domains.mgmt.user.db.get_global_bot_token_for", lambda p: "")
        monkeypatch.setattr("src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
                            lambda p: {"remove_webhook": lambda *a: True})
        monkeypatch.setattr("src.domains.mgmt.user.repo_manager.resolve_bot_username", lambda p: "")
        monkeypatch.setattr("src.domains.mgmt.user.repo_manager.get_collaborator_funcs", lambda p: (None, None))
        monkeypatch.setattr("src.domains.mgmt.user.db.get_repo_credential_value", lambda *a, **k: "")
        monkeypatch.setattr("src.domains.mgmt.repo_key_resolve.resolve_repo_key",
                            lambda k, provider="": (repo_key, []))
        monkeypatch.setattr(user_db, "remove_managed_repo",
                            lambda *a, **k: (_ for _ in ()).throw(RepoManagedRowDeleteError("db down")))
        try:
            import src.domains.mgmt.routes.repos as repos_mod
            from src.domains.mgmt.routes.repos import RepoAction
            try:
                repos_mod.remove_managed_repo(
                    RepoAction(full_name=f"{owner}/{repo_name}", repo_key=repo_key),
                    {"id": 999, "username": "u"})
                raise AssertionError("应当 502 而不是 404")
            except HTTPException as e:
                assert e.status_code == 502, e.status_code
                assert e.detail["error_code"] == "UNBIND_MANAGED_ROW_DELETE_FAILED"
                assert e.detail["retryable"] is True
            assert seen and seen[0][1]["result"] == "managed_row_delete_failed"
        finally:
            _cleanup(repo_key)

class TestRcBotPermissionState:

    def test_status_probe_tri_state(self, monkeypatch):
        from src.domains.mgmt.routes import repos
        from src.domains.mgmt.user import repo_manager

        monkeypatch.setattr(repo_manager, "vcs_user_permission_status",
                            lambda *a, **k: {"state": "ok", "is_maintainer": True,
                                             "role": "maintainer", "access_level": 40})
        assert repos._rc_bot_permission_state("gitcode", "t", "o", "r", "grape_bot") == "valid"

        # 200 + 写门槛以下 → invalid
        monkeypatch.setattr(repo_manager, "vcs_user_permission_status",
                            lambda *a, **k: {"state": "ok", "is_maintainer": False,
                                             "role": "guest", "access_level": 20})
        assert repos._rc_bot_permission_state("gitcode", "t", "o", "r", "grape_bot") == "invalid"

        # 200 + Developer(30) 写有效 → valid（管理档另行复核）
        monkeypatch.setattr(repo_manager, "vcs_user_permission_status",
                            lambda *a, **k: {"state": "ok", "is_maintainer": False,
                                             "role": "developer", "access_level": 30})
        assert repos._rc_bot_permission_state("gitcode", "t", "o", "r", "grape_bot") == "valid"

        # 上游确定性 404（旧适配器会吞成 None）→ denied → invalid
        monkeypatch.undo()  # 清掉上面 vcs_user_permission_status 的打桩，改打真实适配器层
        monkeypatch.setattr(repo_manager, "get_member_permission_status",
                            lambda *a, **k: {"status": 404, "data": None})
        assert repo_manager.vcs_user_permission_status(
            "gitcode", "t", "o", "r", "grape_bot")["state"] == "denied"
        assert repos._rc_bot_permission_state("gitcode", "t", "o", "r", "grape_bot") == "invalid"

        monkeypatch.setattr(repo_manager, "get_github_collaborator_permission_status",
                            lambda *a, **k: {"status": 404, "role": ""})
        assert repo_manager.vcs_user_permission_status(
            "github", "t", "o", "r", "grape_bot")["state"] == "denied"
        assert repos._rc_bot_permission_state("github", "t", "o", "r", "grape_bot") == "invalid"

        monkeypatch.setattr(repo_manager, "get_member_permission_status",
                            lambda *a, **k: {"status": 0, "data": None})
        assert repos._rc_bot_permission_state("gitcode", "t", "o", "r", "grape_bot") == "unknown"

        def _timeout(*a, **k):
            raise RuntimeError("connect timeout")

        monkeypatch.setattr(repo_manager, "vcs_user_permission_status", _timeout)
        assert repos._rc_bot_permission_state("gitcode", "t", "o", "r", "grape_bot") == "unknown"



    def test_unsupported_dialect_is_unknown_not_denied(self, monkeypatch):
        from src.domains.mgmt.user import repo_manager as RM
        monkeypatch.setattr(RM, "_dialect_of", lambda p: "gitlab_v4")
        called = []
        monkeypatch.setattr(RM, "get_member_permission_status",
                            lambda *a, **k: called.append(1) or {"status": 404, "data": None})
        res = RM.vcs_user_permission_status("gitlab", "t", "o", "r", "login")
        assert res["state"] == "unknown"
        assert not called, "未支持方言不应发探针请求"


    def test_gitee_is_unknown_not_denied(self, monkeypatch):
        from src.domains.mgmt.user import repo_manager as RM
        called = []
        monkeypatch.setattr(RM, "get_member_permission_status",
                            lambda *a, **k: called.append(1) or {"status": 401, "data": None})
        res = RM.vcs_user_permission_status("gitee", "t", "o", "r", "login")
        assert res["state"] == "unknown"
        assert not called, "gitee 令牌不得发往 GitCode 探针"


    def test_precheck_failure_is_502_not_404(self, monkeypatch):
        from fastapi import HTTPException
        import src.kernel.session_manager as sm

        _, repo_key = _new_repo()
        owner, repo_name = repo_key.split(":", 1)[1].split("/", 1)
        seen = []

        class _BoomDB:
            def cursor(self):
                raise RuntimeError("db down")

        monkeypatch.setattr(sm, "db", _BoomDB())
        monkeypatch.setattr("src.domains.mgmt.routes.repos.log_audit",
                            lambda ev, **k: seen.append((ev, k.get("detail") or {})))
        monkeypatch.setattr("src.domains.mgmt.repo_key_resolve.resolve_repo_key",
                            lambda k, provider="": (repo_key, []))
        import src.domains.mgmt.routes.repos as repos_mod
        from src.domains.mgmt.routes.repos import RepoAction
        try:
            repos_mod.remove_managed_repo(
                RepoAction(full_name=f"{owner}/{repo_name}", repo_key=repo_key),
                {"id": 999, "username": "u"})
            raise AssertionError("应当 502")
        except HTTPException as e:
            assert e.status_code == 502, e.status_code
            assert e.detail["error_code"] == "UNBIND_PRECHECK_FAILED"
            assert e.detail["retryable"] is True
        assert seen and seen[0][1]["result"] == "precheck_failed"


    def test_empty_bot_username_probes_token_itself(self, monkeypatch):
        from src.domains.mgmt.routes import repos as R
        from src.domains.mgmt.user import repo_manager as RM
        monkeypatch.setattr(RM, "vcs_token_login_status",
                            lambda p, t: {"status": 401, "login": ""})
        assert R._rc_bot_permission_state("gitcode", "stale-token", "o", "r", "") == "invalid"

    def test_empty_bot_username_falls_back_to_token_login(self, monkeypatch):
        from src.domains.mgmt.routes import repos as R
        from src.domains.mgmt.user import repo_manager as RM
        seen = {}
        monkeypatch.setattr(RM, "vcs_token_login_status",
                            lambda p, t: {"status": 200, "login": "grape_bot"})

        def _probe(provider, token, owner, repo, login):
            seen["login"] = login
            return {"state": "ok", "is_maintainer": False, "is_writer": True,
                    "role": "developer", "access_level": 30}

        monkeypatch.setattr(RM, "vcs_user_permission_status", _probe)
        assert R._rc_bot_permission_state("gitcode", "tok", "o", "r", "") == "valid"
        assert seen["login"] == "grape_bot", "应使用令牌 probe 出的 login 再查权限"

class TestStaleRcFallbackBehavior:

    def test_invalid_rc_clears_credential_and_swaps_tokens(self, monkeypatch):
        from src.domains.mgmt.routes import repos as repos_mod
        from src.domains.insight import public as insight_public

        deleted, audits = [], []
        monkeypatch.setattr(repos_mod, "log_audit",
                            lambda ev, **k: audits.append((ev, k.get("detail") or {})))
        monkeypatch.setattr(repos_mod, "_bound_repo_bot_username",
                            lambda *a, **k: "grape_bot")
        monkeypatch.setattr(repos_mod, "_rc_bot_permission_state",
                            lambda *a, **k: "invalid")
        monkeypatch.setattr(insight_public, "delete_repo_credential_value",
                            lambda repo_key, cred_type: deleted.append((repo_key, cred_type)) or 1)

        out = repos_mod._apply_stale_rc_fallback(
            "gitcode", repo_key="gitcode:o/r", api_token="stale-bot-token",
            owner="o", repo_name="r", cred_login="grape_bot", use_path_b=False,
            global_bot_token="global-bot-token", owner_token="owner-token",
            webhook_token="global-bot-token")
        assert out["invalidated"] is True
        assert deleted == [("gitcode:o/r", "bot")], "失效 rc 必须被清掉"
        assert out["api_token"] == "global-bot-token", "失效 rc 令牌不能继续当 bot 身份"
        assert out["webhook_token"] == "global-bot-token"
        assert audits and audits[0][0] == "repos_unmanage"
        assert audits[0][1]["result"] == "stale_rc_invalidated"
        assert audits[0][1]["credentials"] == ["bot"]

    def test_path_b_invalid_rc_uses_owner_token(self, monkeypatch):
        from src.domains.mgmt.routes import repos as repos_mod
        from src.domains.insight import public as insight_public
        monkeypatch.setattr(repos_mod, "_bound_repo_bot_username", lambda *a, **k: "grape_bot")
        monkeypatch.setattr(repos_mod, "_rc_bot_permission_state", lambda *a, **k: "invalid")
        monkeypatch.setattr(insight_public, "delete_repo_credential_value", lambda *a, **k: 1)

        out = repos_mod._apply_stale_rc_fallback(
            "gitcode", repo_key="gitcode:o/r", api_token="stale-bot-token",
            owner="o", repo_name="r", cred_login="grape_bot", use_path_b=True,
            global_bot_token="", owner_token="owner-token",
            webhook_token="owner-token")
        assert out["invalidated"] is True
        assert out["api_token"] == "owner-token"
        assert out["webhook_token"] == "owner-token"

    def test_valid_or_unknown_rc_keeps_everything(self, monkeypatch):
        from src.domains.mgmt.routes import repos as repos_mod
        from src.domains.insight import public as insight_public
        deleted = []
        monkeypatch.setattr(repos_mod, "_bound_repo_bot_username", lambda *a, **k: "grape_bot")
        monkeypatch.setattr(insight_public, "delete_repo_credential_value",
                            lambda *a, **k: deleted.append(a) or 1)
        for state in ("valid", "unknown"):
            monkeypatch.setattr(repos_mod, "_rc_bot_permission_state", lambda *a, **k: state)
            out = repos_mod._apply_stale_rc_fallback(
                "gitcode", repo_key="gitcode:o/r", api_token="rc-token",
                owner="o", repo_name="r", cred_login="grape_bot", use_path_b=False,
                global_bot_token="global-bot-token", owner_token="owner-token",
                webhook_token="global-bot-token")
            assert out["invalidated"] is False
            assert out["api_token"] == "rc-token"
        assert deleted == [], "valid/unknown 不得删除任何凭据"


class TestRemoveNonexistentRepoHasNoSideEffects:

    def test_missing_repo_does_not_touch_credentials(self, monkeypatch):
        from src.domains.mgmt.user.db import remove_managed_repo
        from src.domains.insight import public as insight_public

        calls = []
        monkeypatch.setattr(insight_public, "delete_repo_credentials",
                            lambda *a, **k: calls.append(a) or 0)
        assert remove_managed_repo("gitcode:nosuch/never-hosted") is None
        assert calls == [], "仓库不存在时不得有任何凭据删除副作用"


class TestUnbindWebhook404And502:

    def _run_codes(self, monkeypatch, code_for_token):
        from src.domains.mgmt.routes import repos as repos_mod
        from src.domains.mgmt.routes.repos import RepoAction
        from src.domains.mgmt.user import repo_manager
        from src.domains.mgmt.user.db import add_managed_repo
        import src.kernel.repo_cleanup as repo_cleanup

        _, repo_key = _new_repo()
        owner, repo_name = repo_key.split(":", 1)[1].split("/", 1)
        add_managed_repo(repo_key, owner, repo_name, webhook_id=502)
        calls = []

        def _remove_webhook(token, o, r, webhook_id):
            calls.append(token)
            code = code_for_token(token)
            if code == 200:
                return True
            raise RuntimeError(f"GitCode API DELETE .../hooks failed ({code}): upstream says no")

        monkeypatch.setattr(repos_mod, "_check_unmanage_vcs_permission", lambda *a, **k: None)
        monkeypatch.setattr(repos_mod, "get_user_token_for", lambda *a, **k: "owner-token")
        monkeypatch.setattr("src.domains.mgmt.user.db.get_global_bot_token_for",
                            lambda provider: "global-bot-token")
        monkeypatch.setattr(repo_manager, "get_hosting_provider_config",
                            lambda provider: {"remove_webhook": _remove_webhook})
        monkeypatch.setattr(repo_manager, "resolve_bot_username", lambda provider: "grape_bot")
        monkeypatch.setattr(repo_manager, "get_collaborator_funcs", lambda provider: (None, None))
        monkeypatch.setattr(repo_cleanup, "cascade_cleanup_repo_data", lambda *a, **k: {"tables": 0})
        try:
            return repos_mod.remove_managed_repo(
                RepoAction(full_name=f"{owner}/{repo_name}", repo_key=repo_key),
                {"id": 999, "username": "unbind-user"}), repo_key, calls, None
        except Exception as e:
            return None, repo_key, calls, e

    def test_owner_token_404_is_idempotent_success(self, monkeypatch):
        from src.domains.mgmt.user.db import managed_repo_exists
        result, repo_key, calls, exc = self._run_codes(
            monkeypatch, lambda t: 404 if t == "owner-token" else 200)
        try:
            assert exc is None
            assert result is not None and "已移除仓库" in result["message"]
            assert managed_repo_exists(repo_key) is False, "远端已不存在 → 允许删本地托管行"
            assert calls[0] == "owner-token"
        finally:
            _cleanup(repo_key)

    def test_non_owner_404_does_not_count_as_success(self, monkeypatch):
        from fastapi import HTTPException
        from src.domains.mgmt.user.db import managed_repo_exists
        result, repo_key, calls, exc = self._run_codes(
            monkeypatch, lambda t: 403 if t == "owner-token" else 404)
        try:
            assert result is None, "非 owner 候选的 404 不能当成远端已删除"
            assert isinstance(exc, HTTPException) and exc.status_code == 502
            assert managed_repo_exists(repo_key) is True, "托管行必须保留，避免 DB/远端分叉"
            assert "global-bot-token" in calls, "应继续尝试后续候选而非提前判成功"
        finally:
            _cleanup(repo_key)

    def test_all_candidates_5xx_returns_502_and_keeps_row(self, monkeypatch):
        from fastapi import HTTPException
        from src.domains.mgmt.user.db import managed_repo_exists
        result, repo_key, calls, exc = self._run_codes(monkeypatch, lambda t: 500)
        try:
            assert result is None
            assert isinstance(exc, HTTPException) and exc.status_code == 502
            assert exc.detail["error_code"] == "UNBIND_REMOTE_CLEANUP_FAILED"
            assert exc.detail["retryable"] is True
            assert managed_repo_exists(repo_key) is True
            assert set(calls) >= {"owner-token", "global-bot-token"}
        finally:
            _cleanup(repo_key)


class TestHostRepoStaleRcIntegration:

    def test_host_repo_selfheals_stale_rc_end_to_end(self, monkeypatch):
        from types import SimpleNamespace
        from src.domains.mgmt.routes import repos as R
        from src.domains.mgmt.user import repo_manager as RM
        from src.domains.mgmt.user import db as user_db
        from src.domains.mgmt.auth import credential_resolver as CR
        from src.domains.insight import public as insight
        from src.api import session_store
        from src.domains.runtime import onboarding

        user = {"id": 5464, "username": "i5464u"}
        seen = {"deleted": [], "invites": [], "hooks": []}

        monkeypatch.setattr(CR, "resolve_credential_detailed",
                            lambda *a, **k: SimpleNamespace(ok=True, source="rc",
                                                            token="stale-rc-token",
                                                            login="grape_bot", degraded=()))
        monkeypatch.setattr(R, "_host_owner_conflict", lambda *a, **k: None)
        monkeypatch.setattr(R, "get_user_token_for", lambda *a, **k: "owner-token")
        monkeypatch.setattr(R._host_identity, "resolve_owner_token",
                            lambda legacy, source, api_token: "owner-token")
        monkeypatch.setattr(R, "_v5_host_precheck", lambda *a, **k: None)
        monkeypatch.setattr(R, "_bound_repo_bot_username", lambda *a, **k: "grape_bot")
        monkeypatch.setattr(RM, "get_member_permission_status",
                            lambda *a, **k: {"status": 404, "data": None})
        monkeypatch.setattr(insight, "delete_repo_credential_value",
                            lambda repo_key, cred_type: seen["deleted"].append((repo_key, cred_type)) or 1)

        def _add_collab(owner_token, owner, repo, bot_username, perm="push"):
            seen["invites"].append({"owner_token": owner_token,
                                    "bot_username": bot_username, "perm": perm})
            return True, ""

        monkeypatch.setattr(RM, "add_collaborator", _add_collab)
        monkeypatch.setattr(RM, "accept_bot_invite", lambda *a, **k: True)
        monkeypatch.setattr(RM, "vcs_user_permission",
                            lambda *a, **k: {"is_maintainer": bool(seen["invites"]),
                                             "access_level": 40 if seen["invites"] else 30})
        monkeypatch.setattr(RM, "get_member_permission",
                            lambda *a, **k: {"access_level": 50 if seen["invites"] else 0})
        monkeypatch.setattr(RM, "resolve_bot_username", lambda provider: "grape_bot")
        monkeypatch.setattr(RM, "get_collaborator_funcs",
                            lambda provider: (_add_collab, None))

        def _setup(token, owner, repo, url, secret="", **kw):
            seen["hooks"].append({"token": token, "secret": secret})
            return 4242

        hcfg = {"bot_token": "global-bot-token", "bot_username": "grape_bot",
                "find_webhook": lambda *a, **k: None,
                "remove_webhook": lambda *a, **k: True,
                "setup_webhook": _setup,
                "setup_webhook_kwargs": lambda secret, token, path_b: {},
                "db_token_field": "gitcode_webhook_token",
                "db_bot_token_field": "bot_gitcode_token"}
        monkeypatch.setattr(RM, "get_hosting_provider_config", lambda provider: dict(hcfg))
        monkeypatch.setattr(user_db, "get_webhook_url", lambda: "http://localhost/webhook/gitcode")
        monkeypatch.setattr(user_db, "_rebuild_webhook_url_for_provider", lambda u, p: u)
        monkeypatch.setattr(user_db, "get_webhook_secret", lambda repo_key: "")
        monkeypatch.setattr(user_db, "add_managed_repo", lambda *a, **k: True)
        monkeypatch.setattr(user_db, "mark_user_repo_join", lambda *a, **k: None)
        monkeypatch.setattr(user_db, "invalidate_user_repos", lambda *a, **k: None)
        monkeypatch.setattr(user_db, "get_repo_credential_value", lambda *a, **k: "")
        monkeypatch.setattr(session_store, "ensure_default_agent_sessions", lambda *a, **k: None)
        monkeypatch.setattr(onboarding, "cleanup_stale_repo_data", lambda *a, **k: None)

        result = R.host_repo(R.RepoAction(full_name="i5464org/repo"), dict(user),
                             provider="gitcode")

        assert result["webhook_id"] == 4242
        assert set(seen["deleted"]) == {
            ("gitcode:i5464org/repo", "bot"),
            ("gitcode:i5464org/repo", "webhook"),
            ("gitcode:i5464org/repo", "workflows_write"),
        }
        assert seen["invites"], "失效 rc 后必须重新邀请机器人"
        assert seen["invites"][0]["owner_token"] == "owner-token"
        assert seen["invites"][0]["bot_username"] == "grape_bot"
        assert seen["hooks"] and seen["hooks"][0]["token"] == "global-bot-token"
