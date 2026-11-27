"""GitHub 托管建 webhook 的凭据回归测试（所有者令牌 vs 全局 bot 令牌）。

回归背景：托管 GitHub 仓库时，凭据解析器优先命中全局 bot（source=global），
`host_repo` 拿它去 `POST /repos/{owner}/{repo}/hooks`。GitHub 只允许仓库
**admin** 管理 webhook，平台机器人通常只是 push 协作者，于是上游返回 404
（伪装成“仓库不存在”），外层再折成 502「仓库不存在或无权访问」。

本文件锁定四件事：

1. `_owner_webhook_mode`：github_web 方言恒走所有者令牌 + 随机密钥，
   gitcode/gitee 等 v5 方言维持原有路径 A/B 选择；
2. `_is_webhook_permission_error`：`/hooks` 被 401/403/404 拒绝要单独归类，
   不能混成“仓库不存在”；
3. 三个托管入口（host_repo / create_new_repo 内联托管 / repair_host）的接线：
   建、查、删 webhook 都用所有者令牌，落库 webhook token 列写空串；
4. 失败文案可行动（明确提示管理员权限）。
"""
import os
import re

from src.domains.mgmt.routes import repos

# ===========================================================================
# 1. 纯函数：_owner_webhook_mode
# ===========================================================================

class TestOwnerWebhookMode:
    def test_github_dialect_forces_owner_token_even_with_global_bot(self):
        """有全局 bot token（路径 A）时，GitHub 仍必须用所有者令牌建 hook。"""
        assert repos._owner_webhook_mode({"webhook_dialect": "github_web"}, False) is True

    def test_v5_dialect_keeps_path_a(self):
        """gitcode/gitee 的 v5 钩子维持路径 A（bot 有 maintainer 即可建 hook）。"""
        assert repos._owner_webhook_mode({"webhook_dialect": "gitee_v5"}, False) is False

    def test_path_b_always_owner(self):
        assert repos._owner_webhook_mode({}, True) is True
        assert repos._owner_webhook_mode(None, True) is True

    def test_gitlab_dialect_relies_on_path_b_flag(self):
        """gitlab_v4 的强制路径 B 由 resolve_use_path_b 置位，本函数只尊重入参。"""
        assert repos._owner_webhook_mode({"webhook_dialect": "gitlab_v4"}, False) is False
        assert repos._owner_webhook_mode({"webhook_dialect": "gitlab_v4"}, True) is True

    def test_empty_config_is_path_a(self):
        assert repos._owner_webhook_mode({}, False) is False
        assert repos._owner_webhook_mode(None, False) is False


# ===========================================================================
# 2. 纯函数：_is_webhook_permission_error
# ===========================================================================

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
        """仓不存在仍是 repo_not_found，不能被误归类成 webhook 权限问题。"""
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


# ===========================================================================
# 3. 接线：三个托管入口都用所有者令牌建/查/删 webhook
# ===========================================================================

_REPOS_SRC_PATH = os.path.join(
    os.path.dirname(__file__), "..", "..", "src", "domains", "mgmt", "routes", "repos.py")


def _repos_source() -> str:
    with open(_REPOS_SRC_PATH, encoding="utf-8") as f:
        return f.read()


def _func_body(src: str, name: str) -> str:
    """截取指定顶层函数体（到下一个顶层 def/@router 装饰器为止）。"""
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
        """新建 hook 时密钥必须是随机值，不能拿令牌本身当密钥。"""
        assert "if not _gh_webhook_secret:" in self.body
        assert "_secrets.token_urlsafe(32)" in self.body

    def test_db_webhook_token_column_written_empty(self):
        assert '_gh_db_wh_token = ""' in self.body

    def test_remove_hook_uses_owner_token(self):
        assert '_hcfg["remove_webhook"](_path_b_owner_token()' in self.body
        assert '_hcfg["remove_webhook"](api_token' not in self.body

    def test_failure_classified_with_github_dialect(self):
        assert '_classify_host_failure(e, "github_web")' in self.body


class TestCreateAfterHostWiring:
    def setup_method(self, _method):
        self.body = _func_body(_repos_source(), "create_new_repo")

    def test_owner_mode_derived_from_dialect(self):
        assert "_owner_webhook = _owner_webhook_mode(_hcfg, _use_path_b)" in self.body

    def test_failure_classification_passes_dialect(self):
        assert 'classify_host_failure(e, _hcfg.get("webhook_dialect", ""))' in self.body


class TestRepairHostWiring:
    def setup_method(self, _method):
        self.body = _func_body(_repos_source(), "repair_host")

    def test_owner_mode_derived_from_dialect(self):
        assert "_owner_webhook = _owner_webhook_mode(_cfg, _use_path_b)" in self.body

    def test_hook_token_follows_owner_mode(self):
        assert "_wh_token = api_token if _owner_webhook else bot_token" in self.body

    def test_setup_kwargs_follow_owner_mode(self):
        assert '_cfg["setup_webhook_kwargs"](_wh_password, bot_token, _owner_webhook)' in self.body

    def test_failure_classification_passes_dialect(self):
        assert 'classify_host_failure(_we, _cfg.get("webhook_dialect", ""))' in self.body


class TestDialectScopedClassification:
    """A14-1 回归：/hooks 的 404 归类必须按方言区分。

    github_web：GitHub 只允许仓库 admin 管理 webhook，机器人 push 会拿到伪 404，
    这是权限问题（webhook_permission_denied），不该按“仓库不存在”做退避重试。
    gitee_v5：gitcode/gitee 的 /hooks 404 是“仓库/钩子尚不存在”（建仓后 VCS 未就绪），
    必须保持 repo_not_found 并命中既有退避重试。
    """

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
        """v5 的 404 必须仍在重试白名单内；github 权限拒绝不在白名单（不再白等 65s）。"""
        assert "repo_not_found" in repos._HOST_AFTER_CREATE_RETRYABLE
        assert "webhook_permission_denied" not in repos._HOST_AFTER_CREATE_RETRYABLE
        assert "webhook_credential_expired" not in repos._HOST_AFTER_CREATE_RETRYABLE

    def test_credential_expired_text_is_reauth_actionable(self):
        text = repos._host_error_text("webhook_credential_expired")
        assert "401" in text
        assert "重新" in text


class TestProviderConfig:
    def test_hosting_config_exposes_webhook_dialect(self):
        """host/repair 的方言判定依赖该键，缺了它就退化成“只看 bot token”。"""
        path = os.path.join(
            os.path.dirname(__file__), "..", "..", "src", "domains", "mgmt", "user",
            "repo_manager.py")
        with open(path, encoding="utf-8") as f:
            src = f.read()
        body = _func_body(src, "get_hosting_provider_config")
        assert '"webhook_dialect": _wd' in body