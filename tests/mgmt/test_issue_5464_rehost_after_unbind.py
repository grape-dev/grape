"""Issue #5464：解绑残留 → 重托管自愈 + 托管失败错误分层。

根因：解绑只删 managed_repos，仓库级凭据（grape_t_repo_credentials）残留，
重托管时凭据解析器继续命中 source=rc，于是跳过「邀请 bot 为维护者」，
最终建 webhook 时被上游 403，并被外层统一折成「托管服务暂时不可用（权限不足…）」
混合文案。

本文件锁定：
1. 解绑（`remove_managed_repo`）清掉仓库级 bot/webhook 凭据（无残留）；
2. 重托管遇到残留 webhook 时按「复用并校准 secret / 先删后建」决策；
3. 权限类失败返回 403 可操作指引，暂时性失败返回 502 可重试，文案不混拼。
"""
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
        except Exception as e:  # noqa: BLE001 —— 清理失败要让现场可见（CS3-01）
            import logging
            logging.getLogger(__name__).warning(
                "test cleanup: delete %s %s failed: %s", repo_key, cred_type, e)
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (repo_key,))
        db.commit()


class TestUnbindPurgesRepoCredentials:
    """解绑残留：仓库级凭据必须随托管记录一起清空。"""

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
            # 关键回归：残留 rc 会诱导重托管走 source=rc（跳过 bot 邀请）
            assert get_repo_credential_value(repo_key, "bot") == ""
            assert get_repo_credential_value(repo_key, "webhook") == ""
        finally:
            _cleanup(repo_key)

    def test_rehost_after_unbind_does_not_reuse_stale_repo_bot_credential(self):
        """解绑后再托管：不再存在仓库级 bot 凭据，解析链回落到全局/用户身份。"""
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
            # 重托管解析链看不到残留 rc → 会重新邀请 bot 并重建/复用 webhook
            assert repo_has_bot_credential(repo_key) is False
            assert get_repo_credential_value(repo_key, "bot") == ""
        finally:
            _cleanup(repo_key)


class TestRemoveRouteRemoteCleanup:
    """解绑路由必须删远端 webhook 并清本地凭据，重托管不依赖手工修复。"""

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
    """重托管/修复托管遇到残留 webhook 的复用/重建决策。"""

    @pytest.mark.parametrize("stored_secret, owner_mode, expected", [
        # owner 模式（路径 B / github_web）：库内无密钥 = 旧「令牌当密钥」hook → 重建
        ("", True, "rebuild"),
        # owner 模式且密钥可校准 → 复用
        ("known-secret", True, "reuse"),
        # 路径 A 且库内已有密钥 → 复用（上游错位的存量由轮换引擎按回读修复）
        ("stale-secret", False, "reuse"),
        # 路径 A 且无密钥 → 2026-12-19（无灰度）改为删旧重建（新随机密钥收敛）
        ("", False, "rebuild"),
    ])
    def test_decision(self, stored_secret, owner_mode, expected):
        # Issue #5374 把 #5464 的决策表并入唯一实现 `resolve_webhook_reuse`
        # （原 `_existing_webhook_decision` 已删除）：真值表逐行不变，只是改驱动新接缝。
        from src.domains.mgmt.user import repo_manager as _rm

        out = _rm.resolve_webhook_reuse(
            {"remove_webhook": lambda *a, **kw: True},
            "github:o/r", 9, owner_mode,
            stored_secret=stored_secret, remove_args=("tok", "o", "r"))
        assert out["action"] == expected

    # 复审 CS8-03：删除 inspect.getsource 子串断言（重构即假红、复用例真错抓不到）。
    # 决策矩阵已在上方参数化覆盖；残留 hook 的「先删后建」由下方 TestRepairHostUnbindResidue
    # 的 repair_host 行为用例（find/remove/setup 调用序）保证。


class TestRepairHostUnbindResidue:
    """修复托管：webhook 已建但托管未完成（含解绑残留）→ 删旧重建，幂等收尾。"""

    def test_repair_host_rebuilds_residual_webhook_without_stored_secret(self, monkeypatch):
        from src.domains.mgmt.routes import repos as repos_mod
        from src.domains.mgmt.user import repo_manager
        from src.domains.mgmt.user.db import add_managed_repo, managed_repo_exists

        owner, repo_name = "i5464repair", "repo"
        repo_key = f"gitcode:{owner}/{repo_name}"
        add_managed_repo(repo_key, owner, repo_name, webhook_id=321)
        calls = {"find": 0, "remove": 0, "setup": 0}

        def _find(token, o, r, url):
            calls["find"] += 1
            return 321

        def _remove(token, o, r, hid):
            calls["remove"] += 1
            assert hid == 321
            return True

        def _setup(token, o, r, url, **kwargs):
            calls["setup"] += 1
            return 654

        monkeypatch.setattr(repos_mod, "get_user_token_for", lambda *a, **k: "owner-token")
        # 无托管人 → 会先过认领闸门；本用例只验残留 hook 的重建路径
        monkeypatch.setattr(repos_mod, "_claim_allowed", lambda *a, **k: True)
        monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
        monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                            lambda: "https://grape.example.com/webhook/gitcode")
        # 解绑残留：库内已无 webhook_secret（上次托管/解绑清掉了）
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
            assert calls == {"find": 1, "remove": 1, "setup": 1}
            assert managed_repo_exists(repo_key) is True
        finally:
            _cleanup(repo_key)


class TestHostFailureErrorLayering:
    """权限不足（403 可操作）与上游暂时不可用（502 可重试）必须分开。"""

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
    """复审 Required-1：凭据清理失败必须保留托管行，不留「半清」分叉。"""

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
            # 关键：托管行仍在，用户可重试；否则解绑接口此后 404、残留永不清理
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
    """复审 Required-3：解绑删 webhook 失败要按 401/403 vs 网络 分层。"""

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
            # 两个候选令牌都试过才判死，不是碰一次就放弃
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
        # owner 500（可恢复）+ bot 403（权限）：整体不是纯权限问题 → 502 可重试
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
        # 凭据清理成功，但删托管行失败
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
    """复审 Required-2 / CS3-01：rc 命中先验真实权限，三态不许把瞬时故障当失效。"""

    def test_status_probe_tri_state(self, monkeypatch):
        from src.domains.mgmt.routes import repos
        from src.domains.mgmt.user import repo_manager

        # 200 + maintainer → valid
        monkeypatch.setattr(repo_manager, "vcs_user_permission_status",
                            lambda *a, **k: {"state": "ok", "is_maintainer": True,
                                             "role": "maintainer", "access_level": 40})
        assert repos._rc_bot_permission_state("gitcode", "t", "o", "r", "grape_bot") == "valid"

        # 200 + 低于 maintainer → invalid
        monkeypatch.setattr(repo_manager, "vcs_user_permission_status",
                            lambda *a, **k: {"state": "ok", "is_maintainer": False,
                                             "role": "developer", "access_level": 30})
        assert repos._rc_bot_permission_state("gitcode", "t", "o", "r", "grape_bot") == "invalid"

        # 上游确定性 404（旧适配器会吞成 None）→ denied → invalid
        monkeypatch.undo()  # 清掉上面 vcs_user_permission_status 的打桩，改打真实适配器层
        monkeypatch.setattr(repo_manager, "get_member_permission_status",
                            lambda *a, **k: {"status": 404, "data": None})
        assert repo_manager.vcs_user_permission_status(
            "gitcode", "t", "o", "r", "grape_bot")["state"] == "denied"
        assert repos._rc_bot_permission_state("gitcode", "t", "o", "r", "grape_bot") == "invalid"

        # GitHub 侧 404（旧适配器返回 "" ）→ denied → invalid
        monkeypatch.setattr(repo_manager, "get_github_collaborator_permission_status",
                            lambda *a, **k: {"status": 404, "role": ""})
        assert repo_manager.vcs_user_permission_status(
            "github", "t", "o", "r", "grape_bot")["state"] == "denied"
        assert repos._rc_bot_permission_state("github", "t", "o", "r", "grape_bot") == "invalid"

        # 网络错误 status=0 → unknown（绝不删有效凭据）
        monkeypatch.setattr(repo_manager, "get_member_permission_status",
                            lambda *a, **k: {"status": 0, "data": None})
        assert repos._rc_bot_permission_state("gitcode", "t", "o", "r", "grape_bot") == "unknown"

        # 异常无状态码 → unknown
        def _timeout(*a, **k):
            raise RuntimeError("connect timeout")

        monkeypatch.setattr(repo_manager, "vcs_user_permission_status", _timeout)
        assert repos._rc_bot_permission_state("gitcode", "t", "o", "r", "grape_bot") == "unknown"



    def test_unsupported_dialect_is_unknown_not_denied(self, monkeypatch):
        """复审 Informational-2：无权限探针的方言不得被判 denied（否则会误删有效凭据）。"""
        from src.domains.mgmt.user import repo_manager as RM
        monkeypatch.setattr(RM, "_dialect_of", lambda p: "gitlab_v4")
        called = []
        monkeypatch.setattr(RM, "get_member_permission_status",
                            lambda *a, **k: called.append(1) or {"status": 404, "data": None})
        res = RM.vcs_user_permission_status("gitlab", "t", "o", "r", "login")
        assert res["state"] == "unknown"
        assert not called, "未支持方言不应发探针请求"


    def test_gitee_is_unknown_not_denied(self, monkeypatch):
        """复审 Finding-2：gitee 与 gitcode 共用方言，但探针打 GitCode 端点 → 必须 unknown，不得删凭据。"""
        from src.domains.mgmt.user import repo_manager as RM
        called = []
        monkeypatch.setattr(RM, "get_member_permission_status",
                            lambda *a, **k: called.append(1) or {"status": 401, "data": None})
        res = RM.vcs_user_permission_status("gitee", "t", "o", "r", "login")
        assert res["state"] == "unknown"
        assert not called, "gitee 令牌不得发往 GitCode 探针"


    def test_precheck_failure_is_502_not_404(self, monkeypatch):
        """解绑前置检查读库失败 → 502 可重试，不得 404「仓库未找到」。"""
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
        """Finding-A：老 rc 行无 bot_username 时不能直接判 unknown；令牌 401 应判 invalid。"""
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
            return {"state": "ok", "is_maintainer": False, "role": "developer", "access_level": 30}

        monkeypatch.setattr(RM, "vcs_user_permission_status", _probe)
        assert R._rc_bot_permission_state("gitcode", "tok", "o", "r", "") == "invalid"
        assert seen["login"] == "grape_bot", "应使用令牌 probe 出的 login 再查权限"

class TestStaleRcFallbackBehavior:
    """复审 CS8-02：自愈分支要有行为级断言（走真实 fallback 函数，不靠源码文本）。"""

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
    """复审 CS3-08：未登记的 repo_key 不得先清凭据再报 404。"""

    def test_missing_repo_does_not_touch_credentials(self, monkeypatch):
        from src.domains.mgmt.user.db import remove_managed_repo
        from src.domains.insight import public as insight_public

        calls = []
        monkeypatch.setattr(insight_public, "delete_repo_credentials",
                            lambda *a, **k: calls.append(a) or 0)
        assert remove_managed_repo("gitcode:nosuch/never-hosted") is None
        assert calls == [], "仓库不存在时不得有任何凭据删除副作用"


class TestUnbindWebhook404And502:
    """复审 CS8-02 / CS3-08：404 幂等只认所有者令牌；非权限类失败 → 502 保留托管行。"""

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
        # owner 令牌 403（权限不足），其余候选 404：404 来自未验证候选，不得判成功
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
    """遗留 CS8-02：host_repo 层验证 source=rc → invalid → 清凭据 → 换令牌 → 重新邀请/建 hook。"""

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
        monkeypatch.setattr(RM, "get_member_permission", lambda *a, **k: {"access_level": 50})
        monkeypatch.setattr(RM, "resolve_bot_username", lambda provider: "grape_bot")
        monkeypatch.setattr(RM, "get_collaborator_funcs", lambda provider: (None, None))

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
        # 1) 失效 rc 被清（Issue #5472 起同一凭据口径清 bot/webhook/workflows_write 行）
        assert set(seen["deleted"]) == {
            ("gitcode:i5464org/repo", "bot"),
            ("gitcode:i5464org/repo", "webhook"),
            ("gitcode:i5464org/repo", "workflows_write"),
        }
        # 2) 邀请用全局 bot 令牌，不是失效的 rc 令牌
        assert seen["invites"], "失效 rc 后必须重新邀请机器人"
        assert seen["invites"][0]["owner_token"] == "owner-token"
        assert seen["invites"][0]["bot_username"] == "grape_bot"
        # 3) 建 hook 也用全局 bot 令牌
        assert seen["hooks"] and seen["hooks"][0]["token"] == "global-bot-token"
