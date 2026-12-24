"""GitHub 方言（卡驱动基座 + issues 形态差异）。"""

from src.kernel.config import log
from src.kernel.ports import accounts as _accounts
from src.kernel.ports import im as _im
from src.kernel.ports import repos as _repos
from src.kernel.ports import tokens as _tokens

from .base import GenericVcsProvider, VCSProvider, _require_card


class GitHubProvider(GenericVcsProvider):
    """GitHub 平台（D22：GenericVcsProvider 基座 + 存量委托覆盖，同 GitCode 说明）。"""

    supports_fetch_archive = True
    supports_permission_probe = True

    def __init__(self):
        super().__init__(_require_card("github"))

    def fetch_archive(self, owner, repo, branch="", token=""):
        """来源仓归档：head sha + zipball（不可变 ref，避免 TOCTOU）。"""
        from src.domains.mgmt.plugin_market.source_consistency import (
            _download_github_archive, _github_head)

        branch_used, head_sha = _github_head(owner, repo, token, (branch or "").strip())
        archive = _download_github_archive(owner, repo, head_sha, token)
        return {"ok": True, "archive": archive, "head_sha": head_sha,
                "branch": branch_used}

    def set_default_branch(self, api_token, owner, repo, branch):
        from src.domains.mgmt.user import repo_manager as _rm
        return _rm._set_default_branch_github(api_token, owner, repo, branch)

    def token_login_status(self, token):
        from src.domains.mgmt.user import repo_manager as _rm
        return _rm._token_login_status_github(token)
        # resolve_repo_token/fetch_owner_identity_token 走 GenericVcsProvider 基类：
        # 卡能力位 owner_identity_token_fallback=true（configs/platforms/github.json）
        # 派生回落语义，基类默认实现按 provider_name="github" 查 external_identities
        # ——与原 db.get_github_token 尾段（D32-补丁）同链等价。

    def _repo_scoped(self, fn, *args, _owner: str = "", _repo: str = "", **kwargs):
        """仓库域委托的上游 401 归类（Issue #4411）。

        仓库域调用（协作者 / webhook / 建仓 / 列表）用的就是**仓库凭据**，
        上游 401 说明它已失效，与会话登录无关。这里把 `repo_key` 补进异常，
        让上层渲染指向「仓库凭据」的文案；非 401 原样抛出（既有契约不变，
        例如 `remove_collaborator` 的布尔返回语义不受影响）。
        """
        from src.kernel.credential_errors import as_repo_credential_error
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - 只认 401，其余原样抛
            rk = (f"{self.provider_name}:{_owner}/{_repo}" if _owner and _repo else "")
            err = as_repo_credential_error(
                exc, provider=self.provider_name, repo_key=rk)
            if err is not None:
                raise err from None
            raise

    def get_user_login(self, token: str) -> str:
        return self._repo_scoped(_repos.get_user_github_login, token)

    def add_collaborator(self, api_token, owner, repo, username, permission="push"):
        return self._repo_scoped(_repos.add_github_collaborator, api_token, owner, repo,
                                 username, permission, _owner=owner, _repo=repo)

    def remove_collaborator(self, api_token, owner, repo, username):
        try:
            self._repo_scoped(_repos.remove_github_collaborator, api_token, owner, repo,
                              username, _owner=owner, _repo=repo)
            return True
        except Exception:
            return False

    def accept_collaborator_invite(self, bot_token, owner, repo):
        # D39/S59：存量邀请制语义（PATCH /user/repository_invitations）
        return self._repo_scoped(_repos.accept_github_invite, bot_token, owner, repo,
                                 _owner=owner, _repo=repo)

    def create_repo(self, api_token, name, description="", private=False,
                    owner="", path="", auto_init=False, default_branch="") -> dict:
        # D42/S62：存量委托（owner=组织空间；GitHub 仓库路径恒等于 name，path 忽略）
        return self._repo_scoped(_repos.create_github_repo, api_token=api_token, name=name,
                                 description=description, private=private, owner=owner,
                                 path=path, auto_init=auto_init)

    def find_existing_webhook(self, api_token, owner, repo, webhook_url):
        # D42/S62：存量委托（FR-5.1 空列表=None 不误判）
        return self._repo_scoped(_repos.find_existing_github_webhook, api_token, owner,
                                 repo, webhook_url, _owner=owner, _repo=repo)

    def fetch_repos_with_role(self, api_token) -> "list[dict]":
        # D42/S62：存量委托
        return self._repo_scoped(_repos.fetch_github_repos_with_role, api_token)

    def get_collaborator_permission(self, api_token, owner, repo, username):
        # D42/S62：存量委托（返回 role_name 字符串）
        return self._repo_scoped(_repos.get_github_collaborator_permission, api_token,
                                 owner, repo, username, _owner=owner, _repo=repo)

    def list_collaborators(self, api_token, owner, repo):
        # D44/S66：存量委托（feishu_async 存量实现，含分页与字段形态）
        return self._repo_scoped(_im._fetch_github_collaborators, owner, repo, api_token,
                                 _owner=owner, _repo=repo)

    def setup_webhook(self, api_token, owner, repo, webhook_url, webhook_secret=""):
        return self._repo_scoped(_repos.setup_github_webhook, api_token, owner, repo,
                                 webhook_url, webhook_secret, _owner=owner, _repo=repo)

    def setup_repo_webhook(self, bot_token, owner, repo, webhook_url, webhook_secret=""):
        # D38/S58：存量形态 secret=""（bot token 不作 webhook 凭据，形态在适配器）
        # 2026-12-19：调用方传 secret 时用它（random 模式 GitHub 也应签名投递）
        return self._repo_scoped(_repos.setup_github_webhook, bot_token, owner, repo,
                                 webhook_url, webhook_secret, _owner=owner, _repo=repo)

    def remove_webhook(self, api_token, owner, repo, hook_id):
        try:
            self._repo_scoped(_repos.remove_github_webhook, api_token, owner, repo,
                              int(hook_id), _owner=owner, _repo=repo)
            return True
        except Exception:
            return False
