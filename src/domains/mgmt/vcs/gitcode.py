
from src.kernel.config import log
from src.kernel.ports import accounts as _accounts
from src.kernel.ports import im as _im
from src.kernel.ports import repos as _repos
from src.kernel.ports import tokens as _tokens

from .base import GenericVcsProvider, VCSProvider, _require_card


class GitCodeProvider(GenericVcsProvider):

    # GitCode role enum admin/owner/maintainer: Issue #8322 §4.1.1 (access_level>=40).
    _ADMIN_ACCESS_LEVEL = 40

    supports_fetch_archive = True
    supports_permission_probe = True
    supports_assignee_member_check = True

    def __init__(self):
        super().__init__(_require_card("gitcode"))

    def verify_token(self, token: str) -> dict:
        from src.domains.mgmt.user import repo_manager as _rm

        info = _rm._req("GET", f"{_rm.API_BASE}/user", token)
        if not isinstance(info, dict) or not info:
            raise RuntimeError("GitCode token verify: empty user info")
        return info

    def fetch_archive(self, owner, repo, branch="", token=""):
        from src.domains.mgmt.plugin_market.source_consistency import _gitcode_snapshot

        branch_used, head_sha, archive = _gitcode_snapshot(
            owner, repo, (branch or "").strip(), token)
        return {"ok": True, "archive": archive, "head_sha": head_sha,
                "branch": branch_used}

    def set_default_branch(self, api_token, owner, repo, branch):
        from src.domains.mgmt.user import repo_manager as _rm
        return _rm._set_default_branch_gitcode(api_token, owner, repo, branch)

    def token_login_status(self, token):
        from src.domains.mgmt.user import repo_manager as _rm
        return _rm._token_login_status_gitcode(token)

    def get_user_login(self, token: str) -> str:
        return _repos.get_user_gitcode_login(token)

    def add_collaborator(self, api_token, owner, repo, username, permission="maintainer"):
        ok, _err = _repos.add_collaborator(api_token, owner, repo, username, permission)
        return ok

    def remove_collaborator(self, api_token, owner, repo, username):
        try:
            _repos.remove_collaborator(api_token, owner, repo, username)
            return True
        except Exception:
            return False

    def accept_collaborator_invite(self, bot_token, owner, repo):
        return _repos.accept_invite_for_repo(bot_token, owner, repo)

    def create_repo(self, api_token, name, description="", private=False,
                    owner="", path="", auto_init=False, default_branch="main") -> dict:
        return _repos.create_repo(api_token=api_token, name=name, description=description,
                                  private=private, owner=owner, path=path,
                                  auto_init=auto_init, default_branch=default_branch)

    def find_existing_webhook(self, api_token, owner, repo, webhook_url):
        return _repos.find_existing_webhook(api_token, owner, repo, webhook_url)

    def fetch_repos_with_role(self, api_token) -> "list[dict]":
        return _repos.fetch_repos_with_role(api_token)

    def fetch_repos_with_role_with_status(self, api_token):
        # 委托带状态变体（组织补拉降级标记）；兼容已有桩返回 list
        result = _repos.fetch_repos_with_role(api_token, with_status=True)
        if (isinstance(result, tuple) and len(result) == 2
                and isinstance(result[1], dict)):
            return result
        return result, {"degraded": False, "reasons": []}

    def get_collaborator_permission(self, api_token, owner, repo, username):
        return _repos.get_member_permission(api_token, owner, repo, username)

    host_roles = frozenset({"admin", "owner", "maintainer"})
    admin_roles = frozenset({"admin", "owner", "maintainer"})

    def is_upstream_repo_admin(self, api_token, owner, repo, username):
        pre = self._upstream_admin_common(api_token, owner, username)
        if pre is not None:
            return pre
        from src.domains.mgmt.user import repo_manager as _rm
        from .base import admin_probe_status_result, structured_http_status
        try:
            res = _rm.get_member_permission_status(api_token, owner, repo, username)
        except _rm._PermissionProbeError as exc:
            _rate = str(getattr(exc, "reason", "rate_limited") or "rate_limited") == "rate_limited"
            return admin_probe_status_result(429 if _rate else 503)
        except Exception as exc:
            return admin_probe_status_result(structured_http_status(exc))
        status = int((res or {}).get("status") or 0)
        if status != 200:
            return admin_probe_status_result(status)
        data = (res or {}).get("data")
        if not isinstance(data, dict) or not data:
            return {"state": "unknown", "role": "", "access_level": 0,
                    "reason": "no_permission_data", "upstream_status": 200}
        perm = str(data.get("permission") or "").lower()
        perms = data.get("permissions") if isinstance(data.get("permissions"), dict) else {}
        role = str(data.get("role") or data.get("role_name") or "").lower()
        try:
            lvl = int(data.get("access_level") or 0)
        except (TypeError, ValueError):
            lvl = 0
        allowed = (perm == "admin" or bool(perms.get("admin"))
                   or lvl >= self._ADMIN_ACCESS_LEVEL
                   or role in ("admin", "owner", "maintainer"))
        return {"state": "allowed" if allowed else "denied",
                "role": role or perm, "access_level": lvl,
                "reason": "admin" if allowed else "not_repo_admin",
                "upstream_status": 200}

    def list_collaborators(self, api_token, owner, repo):
        return _im._fetch_gitcode_collaborators(owner, repo, api_token)

    def list_namespace_repos(self, api_token, owner, page=1, per_page=100):
        return _repos.fetch_org_repos(api_token, owner, page=page, per_page=per_page)

    def setup_webhook(self, api_token, owner, repo, webhook_url, webhook_secret=""):
        return _repos.setup_webhook(api_token, owner, repo, webhook_url, webhook_password=webhook_secret)

    def remove_webhook(self, api_token, owner, repo, hook_id):
        try:
            _repos.remove_webhook(api_token, owner, repo, int(hook_id))
            return True
        except Exception:
            return False
