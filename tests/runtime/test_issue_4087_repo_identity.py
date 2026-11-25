"""Issue #4087：仓库身份单点解析 + 出站硬校验回归。

覆盖 Spec 验收标准中的三种畸形输入：
- owner 来自 bot 账号 → REPO_OWNER_IS_BOT；
- repo 为空 → INVALID_REPO_FULL_NAME；
- owner 来自用户登录名 → 不得被派生为目标 owner（REPO_FULL_NAME/repo_key 权威）。

另覆盖：git-repo 畸形路径 400 拦截（不再 405）、404 短熔断、REPO_IDENTITY_SOURCE 可见、
direct 执行分支不再用 exec_account 覆盖 REPO_OWNER（Issue #4087 根因）。
"""
import os
import sys

SRC = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, SRC)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(SRC, "data", "test_sessions.db"))

from src.kernel import repo_key as rk  # noqa: E402


class TestValidateOwnerRepo:
    def test_empty_repo_is_invalid(self):
        # 畸形输入 2：repo 段为空 → 双斜杠路径根因
        assert rk.validate_owner_repo("qq_44826240", "") == rk.REPO_IDENTITY_ERR_INVALID
        assert rk.validate_owner_repo("", "eos-cloud-album") == rk.REPO_IDENTITY_ERR_INVALID

    def test_bot_owner_is_rejected(self):
        # 畸形输入 1：bot 账号当 owner → 404 Project not found 根因
        assert (rk.validate_owner_repo("grape_dev_bot", "eos-cloud-album",
                                       ["grape_dev_bot", "grape_bot"])
                == rk.REPO_IDENTITY_ERR_OWNER_IS_BOT)

    def test_user_login_as_owner_is_syntactically_ok_but_not_bot(self):
        # 畸形输入 3：用户登录名本身是合法字符串，不会被当成 bot；
        # 真正的保护是「不把登录名当 owner」——由 REPO_FULL_NAME/repo_key 派生保证（见下）。
        assert rk.validate_owner_repo("XOcto", "eos-cloud-album", ["grape_dev_bot"]) == ""

    def test_owner_or_repo_with_slash_is_invalid(self):
        assert rk.validate_owner_repo("a/b", "c") == rk.REPO_IDENTITY_ERR_INVALID
        assert rk.validate_owner_repo("a", "b/c") == rk.REPO_IDENTITY_ERR_INVALID

    def test_dot_segments_are_invalid(self):
        assert rk.validate_owner_repo(".", "repo") == rk.REPO_IDENTITY_ERR_INVALID
        assert rk.validate_owner_repo("owner", "..") == rk.REPO_IDENTITY_ERR_INVALID


class TestResolveRepoIdentity:
    def test_repository_is_authoritative_over_login_account(self):
        # 真实 owner 来自 REPO_FULL_NAME；登录名/其它账号不参与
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
        # XOcto 无 '/' → 回退 repo_key（invoked 语义失效但仍有仓库上下文）
        assert res["error"] == ""
        assert res["full_name"] == "alice/eos-cloud-album"
        # 退化：「登录名被当成完整仓名」不应被接受为目标 owner
        assert res["owner"] != "XOcto"

    def test_bot_owner_error_surfaces(self):
        res = rk.resolve_repo_identity("grape_dev_bot/eos-cloud-album", "",
                                       bot_accounts=["grape_dev_bot"])
        assert res["error"] == rk.REPO_IDENTITY_ERR_OWNER_IS_BOT

    def test_no_context_is_not_an_invalid_error(self):
        # 无仓库上下文（chats / 空）不报畸形错误，避免误伤一般对话
        for repo, key in (("", ""), ("", "chat:1"), ("chat:1", "chat:1")):
            assert rk.resolve_repo_identity(repo, key)["error"] == ""


class TestRepoIdentitySource:
    def test_invoked_and_fallback(self):
        assert rk.repo_identity_source("qq/eos", "") == rk.REPO_IDENTITY_SOURCE_INVOKED
        assert rk.repo_identity_source("", "gitcode:qq/eos") == rk.REPO_IDENTITY_SOURCE_FALLBACK
        assert rk.repo_identity_source("", "chat:1") == ""
        assert rk.repo_identity_source("", "") == ""


class TestRepoTokenOutboundValidation:
    """出站前硬校验（_repo_token）：畸形身份 400，合法身份放行到鉴权层（403）。"""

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
        # 合法 owner/repo → 越过身份校验，因非会话 token 而 403（证明未被 400 误拦）
        e = self._token_call("qq_44826240", "eos-cloud-album", ["grape_dev_bot"])
        assert e is not None and e.status_code == 403


class TestGitRepoPathGuard:
    def test_double_slash_path_guarded_400(self):
        from src.api.middleware import _git_repo_identity_guard
        bad = _git_repo_identity_guard("/api/git-repo/grape_dev_bot//issues/63/comments")
        assert bad is not None
        assert bad["error_code"] == rk.REPO_IDENTITY_ERR_INVALID

    def test_normal_and_namespace_paths_pass(self):
        from src.api.middleware import _git_repo_identity_guard
        assert _git_repo_identity_guard("/api/git-repo/qq/eos/issues/63") is None
        # GitLab 多级 owner 命名空间不在路由前置阶段按 '/' 拒绝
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
