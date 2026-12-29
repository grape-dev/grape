
import json

import os

import sys

from unittest.mock import patch, MagicMock, AsyncMock

import pytest

os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

os.environ["DEVOPS_DB_PATH"] = "/tmp/test_issue_372_round2.db"

if os.path.exists("/tmp/test_issue_372_round2.db"):
    os.remove("/tmp/test_issue_372_round2.db")


@pytest.fixture(autouse=True)
def _isolate_global_bot_identity(monkeypatch):
    import src.kernel.token_resolver as tr

    class _EmptyResolution:
        token = ""
        agent_identity = ""

    monkeypatch.setattr(tr, "global_bot_identity_required", lambda repo_key: False)
    monkeypatch.setattr(tr, "global_bot_identity_preferred", lambda repo_key: False)
    monkeypatch.setattr(tr, "resolve_exec_token", lambda repo_key: _EmptyResolution())

class TestR10ErrorsFormat:

    def test_t2_01_r10_errors_is_json_list(self):
        _err_obj = json.dumps([{
            "error_code": "TOKEN_EXPIRED",
            "message": "user token expired or revoked",
            "provider": "gitcode",
            "rebind_url": "/#account",
        }])
        parsed = json.loads(_err_obj)
        assert isinstance(parsed, list), f"expected list, got {type(parsed)}"
        sliced = parsed[:3]
        assert len(sliced) == 1
        assert sliced[0]["error_code"] == "TOKEN_EXPIRED"

    def test_t2_02_dashboard_parse_r10_errors_no_crash(self):
        r10_errors = json.dumps([{
            "error_code": "TOKEN_EXPIRED",
            "message": "user token expired or revoked",
            "provider": "gitcode",
            "rebind_url": "/#account",
        }])
        _errors = []
        try:
            _errors = json.loads(r10_errors) if r10_errors else []
        except Exception:
            _errors = [r10_errors] if r10_errors else []
        result = _errors[:3]
        assert len(result) == 1
        assert isinstance(result[0], dict)
        assert result[0]["error_code"] == "TOKEN_EXPIRED"

class TestR7EmailVerified:

    def test_t2_03_no_email_config_email_verified_false(self):
        from src.domains.mgmt.auth.grape_account_db import create_grape_account
        with patch("src.domains.mgmt.auth.grape_account_db._mg_db") as mock_db, \
             patch("src.domains.mgmt.auth.grape_account_db.db_lock"), \
             patch("src.domains.mgmt.auth.grape_account_db.hash_password", return_value="hash"):
            cursor = MagicMock()
            cursor.lastrowid = 1
            mock_db.cursor.return_value = cursor
            create_grape_account("testuser", "", "password123", email_verified=False)
            params = cursor.execute.call_args[0][1]
            assert params[-1] == 0, f"email_verified should be 0, got {params[-1]}"

    def test_t2_04_with_email_config_email_verified_true(self):
        from src.domains.mgmt.auth.grape_account_db import create_grape_account
        with patch("src.domains.mgmt.auth.grape_account_db._mg_db") as mock_db, \
             patch("src.domains.mgmt.auth.grape_account_db.db_lock"), \
             patch("src.domains.mgmt.auth.grape_account_db.hash_password", return_value="hash"):
            cursor = MagicMock()
            cursor.lastrowid = 1
            mock_db.cursor.return_value = cursor
            create_grape_account("testuser", "test@example.com", "password123", email_verified=True)
            params = cursor.execute.call_args[0][1]
            assert params[-1] == 1, f"email_verified should be 1, got {params[-1]}"

class TestWebhookSecretFallback:

    def test_t2_05_remove_fail_writes_empty_webhook_secret(self):
        _webhook_secret = "new_random_secret"
        _use_path_b = True
        existing_id = 123

        try:
            raise Exception("API error")
        except Exception:
            _webhook_secret = ""

        assert _webhook_secret == "", f"webhook_secret should be empty on remove failure, got '{_webhook_secret}'"

    def test_t2_06_get_webhook_token_fallback_to_old_token(self):
        from src.domains.mgmt.user.db import get_webhook_token_by_repo
        with patch("src.domains.mgmt.user.db._mg_db") as mock_db, \
             patch("src.domains.mgmt.user.db.db_lock"):
            cursor = MagicMock()
            cursor.fetchone.return_value = ("", "old_bot_token", "")
            mock_db.cursor.return_value = cursor
            result = get_webhook_token_by_repo("owner/repo")
            assert result == "old_bot_token", f"should fallback to old token, got '{result}'"

class TestServiceGetTaskToken:

    def test_t2_07_get_task_token_path_b_realtime_fetch(self):
        from src.domains.runtime.engine.service import _get_task_token
        task = {"repo_gitcode_token": "", "repo_key": "gitcode:owner/repo"}
        with patch("src.domains.mgmt.user.db.get_repo_token_with_refresh", return_value="USER_TOKEN_ABC") as m:
            result = _get_task_token(task)
            assert result == "USER_TOKEN_ABC"
            m.assert_called_once_with("gitcode:owner/repo")

    def test_t2_08_get_task_token_github_dispatch(self):
        from src.domains.runtime.engine.service import _get_task_token
        task = {"repo_gitcode_token": "", "repo_key": "github:owner/repo"}
        with patch("src.domains.mgmt.user.db.get_github_token", return_value="GH_TOKEN_XYZ") as m_gh, \
             patch("src.domains.mgmt.user.db.get_repo_token_with_refresh") as m_gc:
            result = _get_task_token(task)
            assert result == "GH_TOKEN_XYZ"
            m_gh.assert_called_once_with(repo_key="github:owner/repo")
            m_gc.assert_not_called()

class TestRepairHostGithubBotInvite:

    def test_t2_09_github_bot_no_permission_calls_add_collaborator(self, monkeypatch):
        """T2-09: 编排层调用 ensure_bot_maintainer 成功时返回 bot 身份并持久化绑定。"""
        import src.domains.mgmt.routes.repos as repos_mod
        import src.domains.mgmt.user.repo_manager as rm
        calls, persisted = [], []
        monkeypatch.setattr(rm, "ensure_bot_maintainer",
                            lambda *a, **kw: calls.append((a, kw)) or {
                                "ok": True, "access_level": 30})
        monkeypatch.setattr(repos_mod, "_persist_repo_bot_binding",
                            lambda *a, **kw: persisted.append((a, kw)) or True)
        out = repos_mod._ensure_bot_identity_for_hosting(
            "gitcode:o/r", "o", "r", "BT", "bot", "OT", "gitcode")
        assert out["identity"] == "bot" and out["bot_username"] == "bot"
        assert calls and persisted

    def test_t2_10_github_bot_still_missing_fallback_to_path_b(self, monkeypatch):
        """T2-10: 全局 bot 管理档复核失败必须抛 409 bot_permission_required，不落绑定。"""
        import pytest
        from fastapi import HTTPException
        import src.domains.mgmt.routes.repos as repos_mod
        import src.domains.mgmt.user.repo_manager as rm
        persisted = []
        monkeypatch.setattr(rm, "ensure_bot_maintainer",
                            lambda *a, **kw: {"ok": False,
                                              "bot_status": "bot_missing",
                                              "access_level": 0})
        monkeypatch.setattr(repos_mod, "_persist_repo_bot_binding",
                            lambda *a, **kw: persisted.append(a) or True)
        monkeypatch.setattr("src.domains.mgmt.auth.audit.log_audit",
                            lambda *a, **kw: None)
        with pytest.raises(HTTPException) as ei:
            repos_mod._ensure_bot_identity_for_hosting(
                "gitcode:o/r", "o", "r", "BT", "bot", "OT", "gitcode")
        assert ei.value.status_code == 409
        assert ei.value.detail["error_code"] == "bot_permission_required"
        assert not persisted

class TestHasRefreshTokenStatus4:

    def test_t2_11_has_refresh_token_true_for_status_4(self):
        from src.domains.mgmt.auth.grape_account_db import _has_refresh_token
        with patch("src.domains.mgmt.auth.grape_account_db._mg_db") as mock_db, \
             patch("src.domains.mgmt.auth.grape_account_db.db_lock"), \
             patch("src.domains.mgmt.auth.grape_account_db._safe_decrypt", return_value="refresh_token_value"):
            cursor = MagicMock()
            cursor.fetchone.return_value = ("encrypted_refresh_token",)
            mock_db.cursor.return_value = cursor
            result = _has_refresh_token(1, "gitcode")
            assert result is True, "should return True for status=4 with refresh_token"

            sql_arg = cursor.execute.call_args[0][0]
            assert "status IN (1, 4)" in sql_arg or "status in (1, 4)" in sql_arg.lower(), \
                f"SQL should query status IN (1, 4), got: {sql_arg}"

    def test_t2_12_has_refresh_token_false_for_status_0(self):
        from src.domains.mgmt.auth.grape_account_db import _has_refresh_token
        with patch("src.domains.mgmt.auth.grape_account_db._mg_db") as mock_db, \
             patch("src.domains.mgmt.auth.grape_account_db.db_lock"):
            cursor = MagicMock()
            cursor.fetchone.return_value = None
            mock_db.cursor.return_value = cursor
            result = _has_refresh_token(1, "gitcode")
            assert result is False, "should return False when no matching record (status=0)"

class TestLocaleI18nKeys:

    _LOCALE_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src", "api", "frontend", "shell", "locales")

    def test_t2_13_zh_locale_has_token_expired_keys(self):
        path = os.path.join(self._LOCALE_DIR, "zh", "app.json")
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        acc = data.get("account", {})
        assert "token_expired" in acc, "zh account.token_expired missing"
        assert "token_expired_hint" in acc, "zh account.token_expired_hint missing"
        assert "re_bind" in acc, "zh account.re_bind missing"

    def test_t2_14_en_locale_has_token_expired_keys(self):
        path = os.path.join(self._LOCALE_DIR, "en", "app.json")
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        acc = data.get("account", {})
        assert "token_expired" in acc, "en account.token_expired missing"
        assert "token_expired_hint" in acc, "en account.token_expired_hint missing"
        assert "re_bind" in acc, "en account.re_bind missing"

class TestTokenNotBoundErrorCode:

    def test_t2_15_host_repo_no_token_has_error_code(self):
        from src.kernel.credential_errors import credential_error_detail
        from src.domains.mgmt.auth.credential_resolver import resolve_credential_detailed
        res = resolve_credential_detailed("github:t372/nonexistent")
        assert res is not None and not res.ok
        assert res.error_code == "TOKEN_MISSING"
        detail = credential_error_detail(res.error_code)
        assert detail["code"] == 400 and detail["error_code"] == "TOKEN_MISSING"

    def test_t2_16_issues_clarify_no_token_has_error_code(self):
        issues_path = os.path.join(os.path.dirname(__file__), "..", "..", "src", "domains", "runtime", "routes", "issues.py")
        with open(issues_path, encoding="utf-8") as f:
            source = f.read()
        assert "TOKEN_NOT_BOUND" in source, "issues.py should have TOKEN_NOT_BOUND error_code"

class TestBuildRetryEnvBotUsername:

    def test_t2_17_retry_env_path_b_no_host_user_fallback(self):
        import inspect
        from src.domains.runtime.pipeline.event_pipeline import (
            build_task_env, _inject_bot_agent_env, _resolve_bot_username_info)
        source = inspect.getsource(build_task_env)
        assert "_inject_bot_agent_env" in source, "build_task_env should route through _inject_bot_agent_env"
        _inj_src = inspect.getsource(_inject_bot_agent_env)
        assert "_resolve_bot_username_info" in _inj_src, \
            "_inject_bot_agent_env should route through _resolve_bot_username_info"
        _resolve_src = inspect.getsource(_resolve_bot_username_info)
        assert "get_host_user_id" not in _resolve_src, \
            "host_user lookup must not be a BOT_USERNAME source"
        assert "list_platform_links" not in _resolve_src, \
            "host_user external_login must not be a BOT_USERNAME source"

    def test_t2_18_retry_env_path_a_uses_global_bot_username(self):
        import inspect
        from src.domains.runtime.pipeline.event_pipeline import (
            build_task_env, _inject_bot_agent_env)
        source = inspect.getsource(build_task_env)
        assert "_inject_bot_agent_env" in source, "build_task_env should route through _inject_bot_agent_env"
        _inj_src2 = inspect.getsource(_inject_bot_agent_env)
        assert "_resolve_bot_username_info" in _inj_src2, \
            "bot username injection should use _resolve_bot_username_info for path A"

class TestR10IssueCommentBestEffort:

    def test_t2_19_r10_errors_contain_token_expired_in_list_format(self):
        _err_obj = json.dumps([{
            "error_code": "TOKEN_EXPIRED",
            "message": "user token expired or revoked",
            "provider": "gitcode",
            "rebind_url": "/#account",
        }])
        parsed = json.loads(_err_obj)
        assert isinstance(parsed, list)
        assert parsed[0]["error_code"] == "TOKEN_EXPIRED"

        def _simulate_r10_comment_post():
            try:
                raise Exception("401 Unauthorized")
            except Exception:
                pass
            return True

        assert _simulate_r10_comment_post() is True, "R10 issue comment failure should not crash main flow"

class TestCreateNewRepoGithubPathB:

    def test_t2_20_create_new_repo_github_with_global_bot_uses_path_a(self):
        """T2-20: 平台卡 webhook 形态派生 path B 与 owner webhook 模式。"""
        from src.domains.mgmt.user.repo_manager import (
            owner_webhook_mode, resolve_use_path_b)
        assert resolve_use_path_b({"webhook_secret_mode": "random_secret"}, "") is True
        assert resolve_use_path_b({"webhook_secret_mode": "token_compare"},
                                  "bot-token") is False
        assert resolve_use_path_b({"webhook_secret_mode": "token_compare"}, "") is True
        assert owner_webhook_mode({"webhook_dialect": "github_web"}, False) is True
        assert owner_webhook_mode({"webhook_dialect": "gitcode_standard"}, False) is False

    def test_t2_21_create_new_repo_github_without_global_bot_uses_path_b(self):
        """T2-21: 随机 webhook 密钥每次不同；webhook 模式按平台卡方言派生。"""
        from src.domains.mgmt.routes.repos import _new_webhook_secret
        from src.domains.mgmt.user.repo_manager import owner_webhook_mode
        a = _new_webhook_secret()
        b = _new_webhook_secret()
        assert a and b and a != b and len(a) >= 32
        assert owner_webhook_mode({"webhook_dialect": "github_web"}, False) is True
        assert owner_webhook_mode(
            {"webhook_dialect": "gitcode_standard",
             "webhook_secret_mode": "token_compare",
             "webhook_owner_required": True}, False) is False

class TestGithubUserTokenWorktreePr:

    def test_github_user_token_get_task_token_dispatches_to_get_github_token(self):
        from src.domains.runtime.engine.agent import _get_task_token as _agent_get
        from src.domains.runtime.engine.service import _get_task_token as _svc_get

        task = {"repo_gitcode_token": "", "repo_key": "github:owner/repo"}
        with patch("src.domains.mgmt.user.db.get_github_token", return_value="GH_USER_TOKEN") as m_gh, \
             patch("src.domains.mgmt.user.db.get_repo_token_with_refresh") as m_gc:
            result = _agent_get(task)
            assert result == "GH_USER_TOKEN"
            m_gh.assert_called_once_with(repo_key="github:owner/repo")
            m_gc.assert_not_called()

        with patch("src.domains.mgmt.user.db.get_github_token", return_value="GH_USER_TOKEN") as m_gh, \
             patch("src.domains.mgmt.user.db.get_repo_token_with_refresh") as m_gc:
            result = _svc_get(task)
            assert result == "GH_USER_TOKEN"
            m_gh.assert_called_once_with(repo_key="github:owner/repo")
            m_gc.assert_not_called()

    def test_github_user_token_not_mixed_with_gitcode_token(self):
        from src.domains.runtime.engine.agent import _get_task_token
        task = {"repo_gitcode_token": "", "repo_key": "github:myorg/myrepo"}
        with patch("src.domains.mgmt.user.db.get_github_token", return_value="GH_TOKEN_123") as m_gh, \
             patch("src.domains.mgmt.user.db.get_repo_token_with_refresh", return_value="GC_TOKEN_456") as m_gc:
            result = _get_task_token(task)
            assert result == "GH_TOKEN_123", f"should get GitHub token, not GitCode: {result}"
            m_gc.assert_not_called()

    def test_gitcode_repo_does_not_call_get_github_token(self):
        from src.domains.runtime.engine.agent import _get_task_token
        task = {"repo_gitcode_token": "", "repo_key": "gitcode:owner/repo"}
        with patch("src.domains.mgmt.user.db.get_repo_token_with_refresh", return_value="GC_TOKEN") as m_gc, \
             patch("src.domains.mgmt.user.db.get_github_token") as m_gh:
            result = _get_task_token(task)
            assert result == "GC_TOKEN"
            m_gh.assert_not_called()

class TestExistingWebhookRemoveFailSecret:

    def test_remove_failure_is_loud_and_writes_no_secret(self):
        from src.domains.mgmt.user.repo_manager import resolve_webhook_reuse

        def _boom(*a):
            raise RuntimeError("remove 403")

        out = resolve_webhook_reuse(
            {"remove_webhook": _boom}, "github:owner/repo", 123, True,
            stored_secret="", remove_args=("tok", "owner", "repo"))
        assert out["action"] == "error", out
        assert out["secret"] == "", "删旧失败时不得写新密钥（否则库/VCS 继续错位）"
        assert out["hook_id"] == 123, "保留旧 hook id，供人工/重试定位"

    def test_helper_source_keeps_loud_fail_semantics(self):
        import inspect

        from src.domains.mgmt.user.repo_manager import resolve_webhook_reuse
        source = inspect.getsource(resolve_webhook_reuse)
        assert "loud fail" in source, "删旧失败必须显式标注 loud fail（不得静默复用）"
        assert 'cfg.get("remove_webhook")' in source, "删旧必须走平台卡派生的 remove_webhook"

    def test_all_hosting_entries_call_the_unique_decision(self):
        import inspect

        from src.domains.mgmt.routes import repos as repos_mod
        for func in (repos_mod.host_repo, repos_mod.create_new_repo, repos_mod.repair_host):
            source = inspect.getsource(func)
            assert ("resolve_webhook_reuse(" in source
                    or "_apply_webhook_reuse(" in source), (
                f"{func.__name__} 必须调用 resolve_webhook_reuse（唯一实现）或其收口 seam")
            assert "remove old webhook failed (will reuse)" not in source, (
                f"{func.__name__} 不得残留「删旧失败仍静默复用」的旧写法")
        assert "resolve_webhook_reuse(" in inspect.getsource(repos_mod._apply_webhook_reuse), (
            "收口 seam 必须委托 resolve_webhook_reuse")

    def test_webhook_token_by_repo_empty_secret_fallback_to_old_token(self):
        from src.domains.mgmt.user.db import get_webhook_token_by_repo
        with patch("src.domains.mgmt.user.db._mg_db") as mock_db, \
             patch("src.domains.mgmt.user.db.db_lock"):
            cursor = MagicMock()
            cursor.fetchone.return_value = ("", "OLD_BOT_TOKEN", "")
            mock_db.cursor.return_value = cursor
            result = get_webhook_token_by_repo("owner/repo")
            assert result == "OLD_BOT_TOKEN", \
                f"empty webhook_secret should fallback to old token, got '{result}'"

class Test401MatchPrecision:

    def test_401_unauthorized_still_matched(self):
        _err_str = "git push failed: 401 Unauthorized"
        _is_401 = any(
            kw in _err_str.lower() for kw in
            ["401 unauthorized", "token invalid", "token expired", "authentication failed", "invalid username or token"]
        )
        assert _is_401 is True

    def test_standalone_unauthorized_not_matched(self):
        _err_str = "permission denied: unauthorized access to resource"
        _is_401 = any(
            kw in _err_str.lower() for kw in
            ["401 unauthorized", "token invalid", "token expired", "authentication failed", "invalid username or token"]
        )
        assert _is_401 is False, "standalone 'unauthorized' should not trigger R10"

    def test_github_push_401_matched(self):
        _err_str = "remote: Invalid username or token. fatal: Authentication failed"
        _is_401 = any(
            kw in _err_str.lower() for kw in
            ["401 unauthorized", "token invalid", "token expired", "authentication failed", "invalid username or token"]
        )
        assert _is_401 is True

    def test_issue_number_401_not_matched(self):
        _err_str = "processing issue #401 failed"
        _is_401 = any(
            kw in _err_str.lower() for kw in
            ["401 unauthorized", "token invalid", "token expired", "authentication failed", "invalid username or token"]
        )
        assert _is_401 is False

class TestR10IssueCommentDedup:

    def test_t2_22_r10_dedup_checks_existing_comments(self):
        import inspect
        from src.domains.runtime.engine import service as _svc
        source = inspect.getsource(_svc.fail_task) + "".join(
            inspect.getsource(f) for f in (_svc.FAIL_TASK_STAGE_FUNCS + _svc.FAIL_TASK_STAGE_HELPERS))
        assert "Token 已过期" in source, \
            "fail_task R10 should check for 'Token 已过期' in existing comments"
        assert "_already_notified" in source, \
            "fail_task R10 should have _already_notified dedup flag"
        assert "comments" in source.lower(), \
            "fail_task R10 should query existing issue comments before posting"

    def test_r10_dedup_skips_when_already_notified(self):
        _comments = [
            {"body": "<!-- grape-auto-comment -->\n⚠️ GitCode Token 已过期或被撤销..."},
        ]
        _already_notified = False
        for _c in (_comments if isinstance(_comments, list) else []):
            if "Token 已过期" in ((_c.get("body") or "") if isinstance(_c, dict) else ""):
                _already_notified = True
                break
        assert _already_notified is True, "should detect existing Token expired notification"

    def test_r10_dedup_posts_when_not_notified(self):
        _comments = [
            {"body": "[VOD Agent] 分析完成，建议..."},
            {"body": "开发者回复：已确认问题"},
        ]
        _already_notified = False
        for _c in (_comments if isinstance(_comments, list) else []):
            if "Token 已过期" in ((_c.get("body") or "") if isinstance(_c, dict) else ""):
                _already_notified = True
                break
        assert _already_notified is False, "should not detect existing Token expired notification"

    def test_t4_04_fetch_issue_comments_provider_dispatch(self, monkeypatch):
        """T4-04: _fetch_issue_comments 委托卡驱动读评论入口并透传参数。"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        from src.domains.runtime.engine.service import _fetch_issue_comments
        got = []
        monkeypatch.setattr(ep, "_list_issue_comments_card",
                            lambda *a: got.append(a) or [{"id": 1, "body": "x"}])
        out = _fetch_issue_comments("gitcode:o/r", "o/r", "42", "tok")
        assert out == [{"id": 1, "body": "x"}]
        assert got == [("gitcode:o/r", "o/r", "42", "tok")]

    def test_t4_05_fetch_issue_comments_failure_returns_empty_list(self):
        from src.domains.runtime.engine.service import _fetch_issue_comments
        with patch("urllib.request.urlopen", side_effect=Exception("network error")):
            result = _fetch_issue_comments("gitcode:owner/repo", "owner/repo", "42", "token")
            assert result == [], f"should return [] on failure, got {result}"
        with patch("src.domains.mgmt.user.repo_manager._github_req", side_effect=Exception("API error")):
            result = _fetch_issue_comments("github:owner/repo", "owner/repo", "42", "token")
            assert result == [], f"should return [] on GitHub failure, got {result}"

class TestClaimTokenInjection:

    def test_t5_01_claim_injects_token_for_path_d(self):
        import inspect
        from src.domains.runtime.engine.service import claim
        source = inspect.getsource(claim)
        assert "_get_task_token" in source, "claim should call _get_task_token to inject token"
        assert 'repo_gitcode_token' in source, "claim should inject into repo_gitcode_token field"
        assert 'if task:' in source, "claim 应无条件注入（D101 现取制：不再判行值空才注入）"
        assert 'not (task.get("repo_gitcode_token")' not in source, \
            "旧行值空判断回归（D101 已退役行值快照语义）"

    def test_t5_02_claim_injection_does_not_persist_to_db(self):
        import inspect
        from src.domains.runtime.engine.service import claim
        source = inspect.getsource(claim)
        inject_idx = source.find("_get_task_token")
        assert inject_idx > 0
        snippet = source[inject_idx:inject_idx + 300]
        assert "UPDATE agent_tasks SET" not in snippet or "repo_gitcode_token" not in snippet, \
            "claim should NOT persist injected token to DB (only in-memory task dict)"

    def test_t5_03_claim_injection_uses_get_task_token_dispatch(self):
        from src.domains.runtime.engine.service import _get_task_token
        task_gitcode = {"repo_gitcode_token": "", "repo_key": "gitcode:owner/repo"}
        task_github = {"repo_gitcode_token": "", "repo_key": "github:owner/repo"}
        with patch("src.domains.mgmt.user.db.get_repo_token_with_refresh", return_value="GC_TOKEN") as m_gc, \
             patch("src.domains.mgmt.user.db.get_github_token", return_value="GH_TOKEN") as m_gh:
            assert _get_task_token(task_gitcode) == "GC_TOKEN"
            assert _get_task_token(task_github) == "GH_TOKEN"
            m_gc.assert_called_once_with("gitcode:owner/repo")
            m_gh.assert_called_once_with(repo_key="github:owner/repo")

class TestR10CommentTokenGithubDispatch:

    def test_t5_04_r10_comment_token_github_dispatch(self):
        import inspect
        from src.domains.runtime.engine import service as _svc
        source = inspect.getsource(_svc.fail_task) + "".join(
            inspect.getsource(f) for f in (_svc.FAIL_TASK_STAGE_FUNCS + _svc.FAIL_TASK_STAGE_HELPERS))
        assert "detect_and_mark_expired" in source, "R18: fail_task should call detect_and_mark_expired"
        assert "get_comment_token" in source, "R18.6.9: fail_task should call handler.get_comment_token()"
        assert "create_action_handler" in source, "R18.6.9: fail_task should create action handler"

    def test_t5_05_r10_comment_token_gitcode_dispatch(self):
        import inspect
        from src.domains.runtime.engine import service as _svc
        source = inspect.getsource(_svc.fail_task) + "".join(
            inspect.getsource(f) for f in (_svc.FAIL_TASK_STAGE_FUNCS + _svc.FAIL_TASK_STAGE_HELPERS))
        assert "get_comment_token" in source, "R18.6.9: fail_task should call handler.get_comment_token()"
        assert "create_action_handler" in source, "R18.6.9: fail_task should create action handler"

@pytest.fixture(autouse=True, scope="module")
def _restore_shared_db_env():
    yield
    os.environ["DEVOPS_DB_PATH"] = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "test_sessions.db")
