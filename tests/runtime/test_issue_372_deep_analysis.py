
import json

from unittest.mock import patch, MagicMock

from fastapi.testclient import TestClient

import pytest

class TestA2ABotTokenPathB:

    def test_get_repo_bot_token_no_global_path_b_returns_host_user_token(self):
        from src.domains.mgmt.user.db import get_repo_bot_token_no_global
        with patch("src.kernel.token_resolver.TokenResolver.read_stored_token", return_value="USER_TOKEN"):
            result = get_repo_bot_token_no_global("gitcode:owner/repo")
            assert result == "USER_TOKEN"

    def test_get_repo_bot_token_no_global_path_a_returns_bot_token(self):
        from src.domains.mgmt.user.db import get_repo_bot_token_no_global
        with patch("src.kernel.token_resolver.TokenResolver.read_stored_token", return_value="BOT_TOKEN"):
            result = get_repo_bot_token_no_global("gitcode:owner/repo")
            assert result == "BOT_TOKEN"

    def test_get_repo_bot_token_no_global_path_b_no_host_user_returns_empty(self):
        from src.domains.mgmt.user.db import get_repo_bot_token_no_global
        with patch("src.kernel.token_resolver.TokenResolver.read_stored_token", return_value=""):
            result = get_repo_bot_token_no_global("gitcode:owner/repo")
            assert result == ""

class TestBotUsernamePathB:

    def test_bot_username_does_not_fallback_to_host_user_external_login(self):
        import src.domains.runtime.pipeline.event_pipeline as ep

        calls = {"host": 0}
        with patch("src.domains.mgmt.user.db.get_global_bot_usernames_for", return_value=[]), \
             patch("src.domains.mgmt.user.db.get_host_user_id",
                   side_effect=lambda _rk: calls.__setitem__("host", calls["host"] + 1) or 42), \
             patch("src.domains.mgmt.auth.grape_account_db.list_platform_links",
                   return_value=[{"provider": "gitcode", "external_login": "host_gc_user"}]):
            assert ep._resolve_bot_username_info("gitcode:owner/repo") == ("", "none")
        assert calls["host"] == 0

    def test_bot_username_uses_global_when_available(self):
        import src.domains.runtime.pipeline.event_pipeline as ep

        with patch("src.domains.mgmt.user.db.get_global_bot_usernames_for",
                   return_value=["global_bot"]):
            assert ep._resolve_bot_username_info("gitcode:owner/repo") == ("global_bot", "global")

class TestStatus4TokenAccess:

    def test_get_oauth_token_returns_token_for_status_4(self):
        with patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_username",
                   return_value={"id": 1}), \
             patch("src.kernel.session_manager.db") as mock_db, \
             patch("src.kernel.session_manager.db_lock"), \
             patch("src.domains.mgmt.auth.credential_crypto.decrypt", return_value="EXPIRED_TOKEN"):
            cursor = MagicMock()
            cursor.fetchone.return_value = ("encrypted_token", 4)
            mock_db.cursor.return_value = cursor
            from src.api.deps import _get_oauth_token_from_identity
            result = _get_oauth_token_from_identity("testuser", "gitcode")
            assert result == "EXPIRED_TOKEN"

    def test_get_oauth_token_returns_token_for_status_1(self):
        with patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_username",
                   return_value={"id": 1}), \
             patch("src.kernel.session_manager.db") as mock_db, \
             patch("src.kernel.session_manager.db_lock"), \
             patch("src.domains.mgmt.auth.credential_crypto.decrypt", return_value="ACTIVE_TOKEN"):
            cursor = MagicMock()
            cursor.fetchone.return_value = ("encrypted_token", 1)
            mock_db.cursor.return_value = cursor
            from src.api.deps import _get_oauth_token_from_identity
            result = _get_oauth_token_from_identity("testuser", "gitcode")
            assert result == "ACTIVE_TOKEN"

    def test_get_oauth_token_returns_empty_for_status_0(self):
        with patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_username",
                   return_value={"id": 1}), \
             patch("src.kernel.session_manager.db") as mock_db, \
             patch("src.kernel.session_manager.db_lock"):
            cursor = MagicMock()
            cursor.fetchone.return_value = None
            mock_db.cursor.return_value = cursor
            from src.api.deps import _get_oauth_token_from_identity
            result = _get_oauth_token_from_identity("testuser", "gitcode")
            assert result == ""

class TestAddManagedRepoHostUserIdPreserved:
    """``add_managed_repo`` 的「存量行不被覆盖」语义。

    ⚠️ patch 目标必须是 ``src.domains.mgmt.user.db._mg_db``（``_MgmtDbProxy``），
    不是模块级的 ``db``。``add_managed_repo`` 早已改走 mgmt 域连接代理
    （三库拓扑下要路由到 ``GRAPE_DSN_MGMT``），patch ``db`` 拦不到任何 SQL ——
    断言会拿一个永远空的 MagicMock 去比对，同时把真实测试库写脏。
    SELECT 返回 8 列，顺序见 ``add_managed_repo`` 里那条 SELECT：
    host_user_id, webhook_secret, bot_gitcode_token, bot_github_token,
    org_id, webhook_id, dev_scene, bot_username
    """

    _EXISTING_ROW = (42, "", "", "", "", 123, "", "")

    def _run(self, *, fetchone, **kwargs):
        from src.domains.mgmt.user.db import add_managed_repo
        with patch("src.domains.mgmt.user.db._mg_db") as mock_db, \
             patch("src.domains.mgmt.user.db.db_lock"), \
             patch("src.kernel.repo_key.to_repo_key", return_value="gitcode:owner/repo"), \
             patch("src.kernel.repo_key.from_repo_key", return_value="owner/repo"):
            cursor = MagicMock()
            cursor.fetchone.return_value = fetchone
            cursor.rowcount = 1
            mock_db.cursor.return_value = cursor
            result = add_managed_repo("gitcode:owner/repo", "owner", "repo", **kwargs)
            executed_sql = [str(call[0][0]) for call in cursor.execute.call_args_list]
            return result, executed_sql

    def test_update_preserves_existing_host_user_id(self):
        result, executed_sql = self._run(fetchone=self._EXISTING_ROW,
                                        webhook_id=123, host_user_id=0)
        assert result is True
        assert any("UPDATE" in sql for sql in executed_sql)
        assert not any("INSERT INTO managed_repos" in sql for sql in executed_sql)

    def test_update_overwrites_when_caller_passes_nonzero(self):
        result, executed_sql = self._run(fetchone=self._EXISTING_ROW,
                                        webhook_id=123, host_user_id=99)
        assert result is True
        assert any("UPDATE" in sql for sql in executed_sql)

    def test_insert_when_no_existing_record(self):
        result, executed_sql = self._run(fetchone=None,
                                        webhook_id=123, host_user_id=42)
        assert result is True
        assert any("INSERT INTO managed_repos" in sql for sql in executed_sql)

class TestGrapeAPICommentMarker:

    def test_create_issue_comment_appends_marker(self):
        """建 issue 的契约状态码是 201（``git_repo_api.py:4156`` ``status_code=201``）。

        用例名沿用历史叫法，但这里打的其实是 ``POST /{owner}/{repo}/issues``——
        建 issue 而非建评论；「comment」相关的断言在
        ``test_create_issue_comment_no_double_marker`` 里。它一度按 200 断言，
        在接口补齐 RESTful 语义后恒红。注意该路由幂等合并命中时**也返回 201**
        （响应体带 ``created=false, merged=true``），所以这里不能靠状态码区分
        新建与合并。
        """
        from src.api.main import app
        from src.api.git_repo_api import get_current_user_or_api_key, _provider
        app.dependency_overrides[get_current_user_or_api_key] = lambda: {"id": 1, "username": "test"}
        app.dependency_overrides[_provider] = lambda: "gitcode"
        client = TestClient(app)
        with patch("src.api.git_repo_api._repo_token", return_value="fake_token"), \
             patch("src.api.git_repo_api._vcs_req", return_value={"id": 999}) as m_req:
            resp = client.post("/api/git-repo/owner/repo/issues",
                               json={"title": "t", "body": "test comment"},
                               headers={"Authorization": "Bearer test"})
            assert resp.status_code == 201
            _post = [c for c in m_req.call_args_list if c.args[1] == "POST"][-1]
            sent_body = _post.args[4]
            assert "<!-- grape-auto-comment -->" in sent_body["body"]
        app.dependency_overrides.clear()

    def test_create_issue_comment_no_double_marker(self):
        from src.api.main import app
        from src.api.git_repo_api import get_current_user_or_api_key, _provider
        app.dependency_overrides[get_current_user_or_api_key] = lambda: {"id": 1, "username": "test"}
        app.dependency_overrides[_provider] = lambda: "gitcode"
        client = TestClient(app)
        with patch("src.api.git_repo_api._repo_token", return_value="fake_token"), \
             patch("src.api.git_repo_api._vcs_req", return_value={"id": 999}) as m_req:
            resp = client.post("/api/git-repo/owner/repo/issues/1/comments",
                               json={"body": "comment with <!-- grape-auto-comment --> already"},
                               headers={"Authorization": "Bearer test"})
            assert resp.status_code == 200
            _post = [c for c in m_req.call_args_list if c.args[1] == "POST"][-1]
            sent_body = _post.args[4]
            assert sent_body["body"].count("<!-- grape-auto-comment -->") == 1
        app.dependency_overrides.clear()

    def test_create_pull_comment_appends_marker(self):
        from src.api.main import app
        from src.api.git_repo_api import get_current_user_or_api_key, _provider
        app.dependency_overrides[get_current_user_or_api_key] = lambda: {"id": 1, "username": "test"}
        app.dependency_overrides[_provider] = lambda: "gitcode"
        client = TestClient(app)
        with patch("src.api.git_repo_api._repo_token", return_value="fake_token"), \
             patch("src.api.git_repo_api._vcs_req", return_value={"id": 999}) as m_req:
            resp = client.post("/api/git-repo/owner/repo/pulls/1/comments",
                               json={"body": "pr review comment"},
                               headers={"Authorization": "Bearer test"})
            assert resp.status_code == 200
            _post = [c for c in m_req.call_args_list if c.args[1] == "POST"][-1]
            sent_body = _post.args[4]
            assert "<!-- grape-auto-comment -->" in sent_body["body"]
        app.dependency_overrides.clear()

class TestWebhookUrlValidation:

    def test_host_repo_empty_webhook_url_returns_400_with_error_code(self):
        from src.api.main import app
        from src.api.deps import require_no_session_token
        app.dependency_overrides[require_no_session_token] = lambda: {"id": 1, "username": "test"}
        client = TestClient(app)
        with patch("src.domains.mgmt.user.db.get_webhook_url", return_value=""), \
             patch("src.domains.mgmt.routes.repos.get_user_token_for", return_value="token"), \
             patch("src.api.deps.get_user_token_for", return_value="token"):
            resp = client.post("/api/repos/host",
                               json={"full_name": "test/repo"},
                               headers={"Authorization": "Bearer test"})
            assert resp.status_code == 400
            detail = resp.json().get("detail", {})
            assert detail.get("error_code") == "WEBHOOK_URL_NOT_CONFIGURED"
        app.dependency_overrides.clear()

    def test_repair_host_empty_webhook_url_returns_400_with_error_code(self):
        import src.domains.mgmt.routes.repos as repos_mod
        import inspect
        source = inspect.getsource(repos_mod.repair_host)
        assert "if not webhook_url" in source
        assert "WEBHOOK_URL_NOT_CONFIGURED" in source

class TestHostingProviderConfig:

    def test_github_provider_config_returns_github_bot_token(self):
        with patch("src.domains.mgmt.user.db.get_global_bot_token_for", return_value="GH_BOT_TOKEN"), \
             patch("src.domains.mgmt.user.repo_manager.resolve_bot_username", return_value="gh_bot"):
            from src.domains.mgmt.user.repo_manager import get_hosting_provider_config
            cfg = get_hosting_provider_config("github")
            assert cfg["bot_token"] == "GH_BOT_TOKEN"
            assert cfg["bot_username"] == "gh_bot"
            assert cfg["webhook_url_suffix"] == "/webhook/github"
            assert cfg["db_token_field"] == "github_webhook_token"
            assert cfg["db_bot_token_field"] == "bot_github_token"

    def test_gitcode_provider_config_returns_gitcode_bot_token(self):
        with patch("src.domains.mgmt.user.db.get_global_bot_token_for", return_value="GC_BOT_TOKEN"), \
             patch("src.domains.mgmt.user.repo_manager.resolve_bot_username", return_value="gc_bot"):
            from src.domains.mgmt.user.repo_manager import get_hosting_provider_config
            cfg = get_hosting_provider_config("gitcode")
            assert cfg["bot_token"] == "GC_BOT_TOKEN"
            assert cfg["bot_username"] == "gc_bot"
            assert cfg["webhook_url_suffix"] == "/webhook/gitcode"
            assert cfg["db_token_field"] == "gitcode_webhook_token"
            assert cfg["db_bot_token_field"] == "bot_gitcode_token"

    def test_github_provider_config_uses_github_webhook_functions(self):
        from src.domains.mgmt.user.repo_manager import get_hosting_provider_config, \
            find_existing_github_webhook, setup_github_webhook, remove_github_webhook, \
            find_existing_webhook, setup_webhook, remove_webhook
        with patch("src.domains.mgmt.user.db.get_global_github_bot_token", return_value=""), \
             patch("src.domains.mgmt.user.db.get_global_github_bot_username", return_value=""):
            cfg = get_hosting_provider_config("github")
            assert cfg["find_webhook"].func is find_existing_github_webhook
            assert cfg["setup_webhook"].func is setup_github_webhook
            assert cfg["remove_webhook"].func is remove_github_webhook

    def test_gitcode_provider_config_uses_gitcode_webhook_functions(self):
        from src.domains.mgmt.user.repo_manager import get_hosting_provider_config, \
            find_existing_github_webhook, setup_github_webhook, remove_github_webhook, \
            find_existing_webhook, setup_webhook, remove_webhook
        with patch("src.domains.mgmt.user.db.get_global_gitcode_bot_token", return_value=""), \
             patch("src.domains.mgmt.user.db.get_global_bot_usernames", return_value=[]):
            cfg = get_hosting_provider_config("gitcode")
            assert cfg["find_webhook"].func is find_existing_webhook
            assert cfg["setup_webhook"].func is setup_webhook
            assert cfg["remove_webhook"].func is remove_webhook

class TestR10TokenExpiryDetection:

    def test_mark_identity_expired_sets_status_4(self):
        with patch("src.domains.mgmt.auth.grape_account_db.db") as mock_db, \
             patch("src.domains.mgmt.auth.grape_account_db.db_lock"):
            cursor = MagicMock()
            cursor.rowcount = 1
            mock_db.cursor.return_value = cursor
            from src.domains.mgmt.auth.grape_account_db import mark_identity_expired
            result = mark_identity_expired(42, "gitcode")
            assert result is True
            executed_sql = cursor.execute.call_args[0][0]
            assert "status=4" in executed_sql
            assert "status=1" in executed_sql

    def test_is_identity_expired_true_for_status_4(self):
        with patch("src.domains.mgmt.auth.grape_account_db.db") as mock_db, \
             patch("src.domains.mgmt.auth.grape_account_db.db_lock"):
            cursor = MagicMock()
            cursor.fetchone.return_value = (4,)
            mock_db.cursor.return_value = cursor
            from src.domains.mgmt.auth.grape_account_db import is_identity_expired
            assert is_identity_expired(42, "gitcode") is True

    def test_is_identity_expired_false_for_status_1(self):
        with patch("src.domains.mgmt.auth.grape_account_db.db") as mock_db, \
             patch("src.domains.mgmt.auth.grape_account_db.db_lock"):
            cursor = MagicMock()
            cursor.fetchone.return_value = (1,)
            mock_db.cursor.return_value = cursor
            from src.domains.mgmt.auth.grape_account_db import is_identity_expired
            assert is_identity_expired(42, "gitcode") is False

    def test_create_external_identity_restores_status_4_to_1(self):
        import uuid as _uuid
        from src.domains.mgmt.auth.grape_account_db import create_external_identity
        from src.kernel.session_manager import db as _db, db_lock as _dl

        uid = 420000 + (_uuid.uuid4().int % 100000)
        ext_id = "uc39r10_" + _uuid.uuid4().hex[:8]
        with _dl:
            _db.cursor().execute(
                "INSERT INTO external_identities (grape_user_id, provider, external_id,"
                " external_login, access_token, refresh_token, status)"
                " VALUES (?,?,?,?,?,?,4)",
                (uid, "gitcode", ext_id, "old_login", "OLD", "OLDRT"))
            _db.commit()
        try:
            result = create_external_identity(
                grape_user_id=uid, provider="gitcode",
                external_id=ext_id, external_login="testuser",
                access_token="NEW_TOKEN", refresh_token="")
            assert result is True
            with _dl:
                row = _db.cursor().execute(
                    "SELECT status, external_login, access_token FROM external_identities"
                    " WHERE grape_user_id=? AND provider='gitcode'", (uid,)).fetchone()
            assert row is not None, "恢复后行应存在（非 INSERT 新行——UNIQUE 约束）"
            assert row[0] == 1, f"status 应恢复 1，Got {row[0]}"
            assert row[1] == "testuser", "external_login 应更新"
            assert row[2] != "OLD" and row[2], "access_token 应更新为新密文"
        finally:
            with _dl:
                _db.cursor().execute(
                    "DELETE FROM external_identities WHERE grape_user_id=?", (uid,))
                _db.commit()

    def test_fail_task_401_triggers_token_expired(self):
        from src.domains.runtime.engine.service import fail_task
        with patch("src.domains.runtime.engine.service.get_task", return_value={
            "repo_key": "gitcode:owner/repo", "issue_id": "#123",
            "event_seq": 1, "issue_session_id": "", "status": "running",
            "agent_type": "coding", "started_at": "2026-01-01T00:00:00",
            "repo_gitcode_token": ""
        }), \
             patch("src.domains.runtime.engine.service.update_task_status") as m_update, \
             patch("src.kernel.token_resolver.TokenResolver.detect_and_mark_expired", return_value="TOKEN_EXPIRED"), \
             patch("src.kernel.token_resolver.TokenResolver.resolve", return_value=MagicMock(level="user", token="", issue_id="#123")), \
             patch("src.kernel.token_resolver.create_action_handler", return_value=None), \
             patch("src.domains.runtime.engine.service.db") as mock_db, \
             patch("src.domains.runtime.engine.service.db_lock"), \
             patch("src.domains.runtime.event_store.update_event_complete"), \
             patch("src.api.event_archive.finalize_event_archive"), \
             patch("src.domains.insight.observability.record_task_terminal", side_effect=lambda *a, **kw: None), \
             patch("src.domains.insight.observability.record_task_failed", side_effect=lambda *a, **kw: None):
            cursor = MagicMock()
            mock_db.cursor.return_value = cursor
            fail_task("task-1", "HTTP 401 Unauthorized", exit_code=-1)
            m_update.assert_called_once()

class TestErrorCodeI18n:

    def test_auth_me_returns_token_expired_providers(self):
        """⚠️ 三处 patch 目标各不相同，改错任何一个都会让用例「假绿」或「恒红」：

        * ``get_grape_account_by_id_read`` —— 读副本拆分后 ``/me`` 改用它，且是在
          处理函数**体内**才 import 的（``grape_auth.py:1233``）。所以必须 patch
          ``grape_account_db`` 上的名字；patch ``grape_auth.get_grape_account_by_id``
          只会凭空造一个没人读的属性，handler 仍走真实查询 → 账号查不到 → 404
          「账号不存在」。本用例历史上就是因此长期红，且报错看着像「路由没挂上」。
        * ``grape_auth.has_password`` —— 模块顶层 ``from ... import has_password``
          已把名字绑进 grape_auth 命名空间，patch 源模块不生效。
        * ``grape_account_db.is_identity_expired`` —— 同样是函数体内 import，patch
          源模块生效。
        """
        from src.api.main import app
        from src.api.deps import require_no_session_token
        app.dependency_overrides[require_no_session_token] = lambda: {"id": 1, "username": "test"}
        client = TestClient(app)
        expired_ident = {"provider": "gitcode", "external_login": "u1",
                         "external_name": "", "external_avatar": "",
                         "created_at": "2026-11-08", "status": 4}
        with patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id_read",
                   return_value={"username": "test", "email": "", "nickname": "", "avatar_url": ""}), \
             patch("src.domains.mgmt.routes.grape_auth.has_password", return_value=True), \
             patch("src.domains.mgmt.routes.grape_auth.get_user_identities", return_value=[expired_ident]), \
             patch("src.domains.mgmt.auth.grape_account_db.is_identity_expired", return_value=True):
            resp = client.get("/api/auth/me", headers={"Authorization": "Bearer test"})
            assert resp.status_code == 200
            data = resp.json()
            assert "token_expired_providers" in data
            assert len(data["token_expired_providers"]) > 0
            ep = data["token_expired_providers"][0]
            assert ep["error_code"] == "TOKEN_EXPIRED"
            assert ep["provider"] == "gitcode"
            assert "message" in ep
            assert "rebind_url" in ep
        app.dependency_overrides.clear()

    def test_locale_files_have_error_namespace(self):
        import os
        en_path = os.path.join(os.path.dirname(__file__), "..", "..", "src", "api", "frontend", "shell", "locales", "en", "app.json")
        zh_path = os.path.join(os.path.dirname(__file__), "..", "..", "src", "api", "frontend", "shell", "locales", "zh", "app.json")
        with open(en_path) as f:
            en = json.load(f)
        with open(zh_path) as f:
            zh = json.load(f)
        assert "error" in en
        assert "error" in zh
        for code in ["TOKEN_EXPIRED", "TOKEN_NOT_BOUND", "WEBHOOK_URL_NOT_CONFIGURED", "PERMISSION_DENIED", "UNKNOWN"]:
            assert code in en["error"], f"Missing en error.{code}"
            assert code in zh["error"], f"Missing zh error.{code}"

    def test_host_repo_permission_denied_has_error_code(self):
        """非 owner 认领被拒的 error_code 已细化为 ``REPO_CLAIM_FORBIDDEN``。

        原来断言的是笼统的 ``PERMISSION_DENIED``；托管权限拆分后，403 走
        ``repo_ownership._raise_claim_forbidden``，抛出的是更具体的
        ``REPO_CLAIM_FORBIDDEN``（``repo_ownership.py:302``），并附带 repo_key
        与「需要上游 admin/owner 权限」的说明。笼统码本身仍用于其它越权场景，
        所以这里不能放宽成「只要是 403 就算过」——那会掩盖误分类。
        """
        from src.api.main import app
        from src.api.deps import require_no_session_token
        app.dependency_overrides[require_no_session_token] = lambda: {"id": 1, "username": "test"}
        client = TestClient(app)
        with patch("src.domains.mgmt.user.db.get_webhook_url", return_value="https://example.com/webhook/gitcode"), \
             patch("src.domains.mgmt.routes.repos.get_user_token_for", return_value="token"), \
             patch("src.api.deps.get_user_token_for", return_value="token"), \
             patch("src.domains.mgmt.routes.repos.with_oauth_token", side_effect=lambda u, p, fn: fn("token")), \
             patch("src.domains.mgmt.user.repo_manager._req", return_value={"login": "notowner"}):
            resp = client.post("/api/repos/host",
                               json={"full_name": "test/repo"},
                               headers={"Authorization": "Bearer test"})
            assert resp.status_code in (403, 502)
            if resp.status_code == 403:
                detail = resp.json().get("detail", {})
                assert detail.get("error_code") == "REPO_CLAIM_FORBIDDEN"
                # repo_key 是「平台:全名」的复合键，不是裸 full_name
                assert detail.get("repo_key") == "gitcode:test/repo"
        app.dependency_overrides.clear()

class TestIsUserTokenRepo:

    def test_is_user_token_repo_true_when_all_bot_empty_and_host_user_exists(self):
        with patch("src.domains.mgmt.user.db.db") as mock_db, \
             patch("src.domains.mgmt.user.db.db_lock"), \
             patch("src.domains.mgmt.user.db._get_global_bot_token", return_value=""), \
             patch("src.domains.mgmt.user.db.get_host_user_id", return_value=42):
            cursor = MagicMock()
            cursor.fetchone.return_value = None
            mock_db.cursor.return_value = cursor
            from src.domains.mgmt.user.db import _is_user_token_repo
            assert _is_user_token_repo("gitcode:owner/repo") is True

    def test_is_user_token_repo_false_when_global_bot_exists(self):
        with patch("src.domains.mgmt.user.db.db") as mock_db, \
             patch("src.domains.mgmt.user.db.db_lock"), \
             patch("src.domains.mgmt.user.db._get_global_bot_token", return_value="GLOBAL_BOT"), \
             patch("src.domains.mgmt.user.db.get_host_user_id", return_value=0):
            cursor = MagicMock()
            cursor.fetchone.return_value = None
            mock_db.cursor.return_value = cursor
            from src.domains.mgmt.user.db import _is_user_token_repo
            assert _is_user_token_repo("gitcode:owner/repo") is False

    def test_is_user_token_repo_true_when_path_b_with_global_bot(self):
        with patch("src.domains.mgmt.user.db.db") as mock_db, \
             patch("src.domains.mgmt.user.db.db_lock"), \
             patch("src.domains.mgmt.user.db._get_global_bot_token", return_value="GLOBAL_BOT"), \
             patch("src.domains.mgmt.user.db.get_host_user_id", return_value=42):
            cursor = MagicMock()
            cursor.fetchone.return_value = None
            mock_db.cursor.return_value = cursor
            from src.domains.mgmt.user.db import _is_user_token_repo
            assert _is_user_token_repo("gitcode:owner/repo") is True

    def test_is_user_token_repo_false_when_no_host_user(self):
        with patch("src.domains.mgmt.user.db.db") as mock_db, \
             patch("src.domains.mgmt.user.db.db_lock"), \
             patch("src.domains.mgmt.user.db._get_global_bot_token", return_value=""), \
             patch("src.domains.mgmt.user.db.get_host_user_id", return_value=0):
            cursor = MagicMock()
            cursor.fetchone.return_value = None
            mock_db.cursor.return_value = cursor
            from src.domains.mgmt.user.db import _is_user_token_repo
            assert _is_user_token_repo("gitcode:owner/repo") is False

class TestGetTaskRepoToken:

    def test_bot_token_written_to_task_row(self):
        from src.kernel.token_resolver import TokenResult
        _mock_result = MagicMock()
        _mock_result.token = "BOT_TOKEN"
        _mock_result.level = "repo_bot"
        with patch("src.kernel.token_resolver.TokenResolver.resolve", return_value=_mock_result):
            from src.domains.runtime.pipeline.event_pipeline import _get_task_repo_token
            result = _get_task_repo_token("gitcode:owner/repo")
            assert result == "BOT_TOKEN"

    def test_user_token_writes_empty_to_task_row(self):
        from src.kernel.token_resolver import TokenResult
        _mock_result = MagicMock()
        _mock_result.token = "USER_TOKEN"
        _mock_result.level = "user"
        with patch("src.kernel.token_resolver.TokenResolver.resolve", return_value=_mock_result):
            from src.domains.runtime.pipeline.event_pipeline import _get_task_repo_token
            result = _get_task_repo_token("gitcode:owner/repo")
            assert result == ""

    def test_github_user_token_writes_empty(self):
        _mock_result = MagicMock()
        _mock_result.token = "GH_USER_TOKEN"
        _mock_result.level = "user"
        with patch("src.kernel.token_resolver.TokenResolver.resolve", return_value=_mock_result):
            from src.domains.runtime.pipeline.event_pipeline import _get_task_repo_token
            result = _get_task_repo_token("github:owner/repo")
            assert result == ""

    def test_empty_repo_key_returns_empty(self):
        from src.domains.runtime.pipeline.event_pipeline import _get_task_repo_token
        assert _get_task_repo_token("") == ""
