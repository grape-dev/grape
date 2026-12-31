
from src.kernel.config import log
from src.kernel.ports import accounts as _accounts
from src.kernel.ports import im as _im
from src.kernel.ports import repos as _repos
from src.kernel.ports import tokens as _tokens

from .base import GenericVcsProvider, VCSProvider, _require_card, structured_http_status


class GitLabProvider(GenericVcsProvider):

    # GitLab role enum Maintainer: Issue #8322 §4.1.1 (>=40 includes Maintainer).
    _GL_MAINTAINER = 40

    supports_fetch_archive = False
    supports_permission_probe = True
    permission_probe_returns_role_dict = True

    def fetch_archive(self, owner, repo, branch="", token=""):
        return {"ok": False, "unsupported": True,
                "error": "该平台暂不支持来源归档读取: gitlab"}

    def __init__(self, card=None):
        super().__init__(card or _require_card("gitlab"))

    def _pid(self, owner, repo) -> str:
        import urllib.parse as _up
        return f"/projects/{_up.quote(f'{owner}/{repo}', safe='')}"

    def verify_token(self, token: str) -> dict:
        info = self._http("GET", "/user", token)
        if not isinstance(info, dict) or not info:
            raise RuntimeError("GitLab token verify: empty user info")
        out = dict(info)
        if not out.get("login"):
            out["login"] = str(out.get("username") or "")
        return out

    def token_expiry(self, token: str) -> dict:
        try:
            pat = self._http("GET", "/personal_access_tokens/self", token)
        except Exception:
            return {}
        if not isinstance(pat, dict) or not pat.get("expires_at"):
            return {}
        return {
            "expires_at": str(pat.get("expires_at") or ""),
            "scopes": pat.get("scopes") or [],
            "revoked": bool(pat.get("revoked")),
        }

    def get_user_login(self, token: str) -> str:
        return str(self.verify_token(token).get("username", ""))

    def add_collaborator(self, api_token, owner, repo, username, permission="maintainer") -> tuple[bool, str]:
        self.last_add_error = ""
        self.last_add_status = 0
        try:
            users = self._http("GET", f"/users?username={username}", api_token)
            uid = 0
            if isinstance(users, list) and users and isinstance(users[0], dict):
                uid = int(users[0].get("id", 0) or 0)
            if not uid:
                self.last_add_error = f"user not found: {username}"
                return False, self.last_add_error
            params = {"user_id": uid, "access_level": self._GL_MAINTAINER}
            _url = f"{self._pid(owner, repo)}/members"
            try:
                self._http("POST", _url, api_token, params)
            except Exception as exc:
                if int(getattr(exc, "status_code", 0) or 0) != 409:
                    raise
                self._http("PUT", f"{_url}/{uid}", api_token, {"access_level": self._GL_MAINTAINER})
            return True, ""
        except Exception as exc:
            self.last_add_error = str(exc)
            self.last_add_status = structured_http_status(exc)
            return False, self.last_add_error

    def remove_collaborator(self, api_token, owner, repo, username):
        try:
            users = self._http("GET", f"/users?username={username}", api_token)
            uid = 0
            if isinstance(users, list) and users and isinstance(users[0], dict):
                uid = int(users[0].get("id", 0) or 0)
            if not uid:
                return False
            self._http("DELETE", f"{self._pid(owner, repo)}/members/{uid}", api_token)
            return True
        except Exception:
            return False

    def accept_collaborator_invite(self, bot_token, owner, repo) -> bool:
        return True

    def list_create_spaces(self, api_token: str) -> "list[dict]":
        try:
            rows = self._http("GET", "/groups?min_access_level=30&per_page=100", api_token)
        except Exception as e:
            log.warning(f"gitlab list_create_spaces failed: {e}")
            return []
        out = []
        for g in rows if isinstance(rows, list) else []:
            if not isinstance(g, dict):
                continue
            path = str(g.get("full_path") or "")
            if path:
                out.append({"path": path, "name": str(g.get("name") or path), "kind": "group"})
        return out

    def resolve_namespace(self, api_token: str, owner: str) -> "dict | None":
        import urllib.parse as _up

        if not owner:
            return None
        try:
            group = self._http("GET", "/groups/" + _up.quote(owner, safe=""), api_token)
            if isinstance(group, dict) and \
                    str(group.get("full_path") or "").lower() == owner.lower():
                return {"id": int(group.get("id") or 0),
                        "path": str(group.get("full_path") or owner)}
        except Exception as e:
            log.debug(f"gitlab namespace lookup by full_path failed ({owner}): {e}")
        try:
            rows = self._http("GET", f"/namespaces?search={_up.quote(owner, safe='')}&per_page=100",
                              api_token)
        except Exception as e:
            log.warning(f"gitlab namespace lookup failed ({owner}): {e}")
            return None
        for ns in rows if isinstance(rows, list) else []:
            if isinstance(ns, dict) and str(ns.get("full_path") or "").lower() == owner.lower():
                try:
                    return {"id": int(ns.get("id") or 0),
                            "path": str(ns.get("full_path") or owner)}
                except Exception:
                    return None
        return None

    def create_repo(self, api_token, name, description="", private=False,
                    owner="", path="", auto_init: bool = True, default_branch: str = "") -> dict:
        body = {"name": name, "description": description or "",
                "visibility": "private" if private else "public",
                "initialize_with_readme": bool(auto_init)}
        if default_branch and not auto_init:
            body["default_branch"] = default_branch
        if path and path != name:
            body["path"] = path
        if owner:
            ns = self.resolve_namespace(api_token, owner)
            if not ns or not ns.get("id"):
                return {"error": f"所属空间不存在或无建仓权限: {owner}"}
            body["namespace_id"] = ns["id"]
        try:
            info = self._http("POST", "/projects", api_token, body)
        except Exception as e:
            return {"error": f"上游拒绝建仓: {e}"}
        return self.normalize_created_repo(info)

    def find_existing_webhook(self, api_token, owner, repo, webhook_url):
        from src.kernel.vcs_gitlab_hooks import find_hook

        try:
            return find_hook(self._card.api_base, api_token, owner, repo, webhook_url)
        except Exception as e:
            log.warning(f"gitlab find_existing_webhook failed {owner}/{repo}: {e}")
            raise

    def fetch_repos_with_role(self, api_token) -> "list[dict]":
        projects: list = []
        page = 1
        while True:
            batch = self._http(
                "GET", f"/projects?membership=true&per_page=100&page={page}", api_token)
            if not isinstance(batch, list):
                break
            projects.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        out = []
        for p in projects:
            if not isinstance(p, dict):
                continue
            full = p.get("path_with_namespace") or ""
            perms = (p.get("permissions") or {})
            proj_access = ((perms.get("project_access") or {}).get("access_level", 0) or 0)
            group_access = ((perms.get("group_access") or {}).get("access_level", 0) or 0)
            out.append({
                "full_name": full, "name": p.get("path", ""),
                "owner": full.rsplit("/", 1)[0] if "/" in full else "",
                "is_admin": max(int(proj_access), int(group_access)) >= self._GL_MAINTAINER,
                "html_url": p.get("web_url", ""),
            })
        return out

    host_roles = frozenset({"admin", "owner", "maintainer"})
    admin_roles = frozenset({"admin", "owner", "maintainer"})

    def is_upstream_repo_admin(self, api_token, owner, repo, username):
        pre = self._upstream_admin_common(api_token, owner, username)
        if pre is not None:
            return pre
        from .base import admin_probe_status_result, structured_http_status
        try:
            res = self.get_collaborator_permission(api_token, owner, repo, username)
        except Exception as exc:
            return admin_probe_status_result(structured_http_status(exc))
        if not isinstance(res, dict):
            return {"state": "unknown", "role": "", "access_level": 0,
                    "reason": "no_permission_data", "upstream_status": 200}
        try:
            lvl = int(res.get("access_level") or 0)
        except (TypeError, ValueError):
            lvl = 0
        perm = str(res.get("permission") or "").lower()
        if lvl == 0 and not perm and not res.get("role"):
            return {"state": "denied", "role": "", "access_level": 0,
                    "reason": "not_repo_admin", "upstream_status": 200}
        allowed = lvl >= self._GL_MAINTAINER or perm == "admin"
        return {"state": "allowed" if allowed else "denied",
                "role": "admin" if allowed else str(res.get("role") or ""),
                "access_level": lvl,
                "reason": "admin" if allowed else "not_repo_admin",
                "upstream_status": 200}

    def get_collaborator_permission(self, api_token, owner, repo, username):
        users = self._http("GET", f"/users?username={username}", api_token)
        uid = 0
        if isinstance(users, list) and users and isinstance(users[0], dict):
            uid = int(users[0].get("id", 0) or 0)
        if not uid:
            return {"access_level": 0, "permission": ""}
        try:
            m = self._http("GET", f"{self._pid(owner, repo)}/members/all/{uid}", api_token)
        except Exception as e:
            from src.domains.mgmt.user.repo_manager import _extract_http_code
            if _extract_http_code(e) == 404:
                return {"access_level": 0, "permission": ""}
            raise
        if isinstance(m, dict):
            lvl = int(m.get("access_level", 0) or 0)
            return {"access_level": lvl, "permission": "admin" if lvl >= self._GL_MAINTAINER else ""}
        return {"access_level": 0, "permission": ""}

    def revoke_token(self, token: str) -> bool:
        if not token:
            return False
        try:
            self._http("DELETE", "/personal_access_tokens/self", token)
            return True
        except Exception as e:
            log.warning(f"gitlab revoke_token failed: {e}")
            return False

    def list_collaborators(self, api_token, owner, repo):
        members = self._http("GET", f"{self._pid(owner, repo)}/members/all?per_page=100", api_token)
        if not isinstance(members, list):
            return []
        return [{"login": m.get("username", ""), "id": m.get("id", 0)} for m in members if isinstance(m, dict)]

    def setup_webhook(self, api_token, owner, repo, webhook_url, webhook_secret=""):
        from src.kernel.vcs_gitlab_hooks import setup_hook

        return setup_hook(self._card.api_base, api_token, owner, repo, webhook_url, webhook_secret)

    def remove_webhook(self, api_token, owner, repo, hook_id):
        from src.kernel.vcs_gitlab_hooks import remove_hook

        try:
            return remove_hook(self._card.api_base, api_token, owner, repo, hook_id)
        except Exception as e:
            log.warning(f"gitlab remove_webhook failed {owner}/{repo} hook={hook_id}: {e}")
            return False
