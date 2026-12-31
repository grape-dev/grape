
from src.kernel.config import log
from src.kernel.ports import accounts as _accounts
from src.kernel.ports import im as _im
from src.kernel.ports import repos as _repos
from src.kernel.ports import tokens as _tokens

from .base import GenericVcsProvider, VCSProvider, _require_card


class GitHubProvider(GenericVcsProvider):

    supports_fetch_archive = True
    supports_permission_probe = True

    def __init__(self):
        super().__init__(_require_card("github"))

    def fetch_archive(self, owner, repo, branch="", token=""):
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

    def _repo_scoped(self, fn, *args, _owner: str = "", _repo: str = "", **kwargs):
        from src.kernel.credential_errors import as_repo_credential_error
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            rk = (f"{self.provider_name}:{_owner}/{_repo}" if _owner and _repo else "")
            err = as_repo_credential_error(
                exc, provider=self.provider_name, repo_key=rk)
            if err is not None:
                raise err from None
            raise

    def get_user_login(self, token: str) -> str:
        return self._repo_scoped(_repos.get_user_github_login, token)

    def add_collaborator(self, api_token, owner, repo, username, permission="maintain") -> tuple[bool, str]:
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
        return self._repo_scoped(_repos.accept_github_invite, bot_token, owner, repo,
                                 _owner=owner, _repo=repo)

    def create_repo(self, api_token, name, description="", private=False,
                    owner="", path="", auto_init=False, default_branch="") -> dict:
        return self._repo_scoped(_repos.create_github_repo, api_token=api_token, name=name,
                                 description=description, private=private, owner=owner,
                                 path=path, auto_init=auto_init)

    def find_existing_webhook(self, api_token, owner, repo, webhook_url):
        return self._repo_scoped(_repos.find_existing_github_webhook, api_token, owner,
                                 repo, webhook_url, _owner=owner, _repo=repo)

    def fetch_repos_with_role(self, api_token) -> "list[dict]":
        return self._repo_scoped(_repos.fetch_github_repos_with_role, api_token)

    def get_collaborator_permission(self, api_token, owner, repo, username):
        return self._repo_scoped(_repos.get_github_collaborator_permission, api_token,
                                 owner, repo, username, _owner=owner, _repo=repo)

    def get_repo_owner_type_status(self, api_token, owner, repo):
        from src.domains.mgmt.user import repo_manager as _rm
        return _rm.get_github_repo_owner_type_status(api_token, owner, repo)

    host_roles = frozenset({"admin", "owner"})
    admin_roles = frozenset({"admin", "owner"})

    def is_upstream_repo_admin(self, api_token, owner, repo, username):
        pre = self._upstream_admin_common(api_token, owner, username)
        if pre is not None:
            return pre
        from src.domains.mgmt.user import repo_manager as _rm
        from .base import admin_probe_status_result, structured_http_status
        try:
            res = _rm.get_github_collaborator_permission_status(
                api_token, owner, repo, username)
        except Exception as exc:
            return admin_probe_status_result(structured_http_status(exc))
        status = int((res or {}).get("status") or 0)
        if status != 200:
            return admin_probe_status_result(status)
        role = str((res or {}).get("role") or "").strip().lower()
        if not role:
            return {"state": "unknown", "role": "", "access_level": 0,
                    "reason": "no_permission_data", "upstream_status": 200}
        if role in ("admin", "owner"):
            return {"state": "allowed", "role": role, "access_level": 50,
                    "reason": "admin", "upstream_status": 200}
        if role in ("maintain", "write", "push", "triage", "read", "pull"):
            return {"state": "denied", "role": role, "access_level": 0,
                    "reason": "not_repo_admin", "upstream_status": 200}
        return {"state": "unknown", "role": role, "access_level": 0,
                "reason": "no_permission_data", "upstream_status": 200}

    def list_collaborators(self, api_token, owner, repo):
        return self._repo_scoped(_im._fetch_github_collaborators, owner, repo, api_token,
                                 _owner=owner, _repo=repo)

    def setup_webhook(self, api_token, owner, repo, webhook_url, webhook_secret=""):
        return self._repo_scoped(_repos.setup_github_webhook, api_token, owner, repo,
                                 webhook_url, webhook_secret, _owner=owner, _repo=repo)

    def setup_repo_webhook(self, bot_token, owner, repo, webhook_url, webhook_secret=""):
        return self._repo_scoped(_repos.setup_github_webhook, bot_token, owner, repo,
                                 webhook_url, webhook_secret, _owner=owner, _repo=repo)

    def remove_webhook(self, api_token, owner, repo, hook_id):
        try:
            self._repo_scoped(_repos.remove_github_webhook, api_token, owner, repo,
                              int(hook_id), _owner=owner, _repo=repo)
            return True
        except Exception:
            return False
