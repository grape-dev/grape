from __future__ import annotations

from src.kernel.config import log

from .base import GenericVcsProvider, _require_card


class GiteeProvider(GenericVcsProvider):

    # Gitee OpenAPI role enum (admin=50/developer=30/read=20): Issue #8322 §4.1.1.
    _ADMIN_ACCESS_LEVEL = 50
    _DEVELOPER_ACCESS_LEVEL = 30
    _READ_ACCESS_LEVEL = 20

    supports_fetch_archive = False
    supports_permission_probe = True
    permission_probe_returns_role_dict = True
    collaborator_family = "gitee_generic"

    def __init__(self):
        super().__init__(_require_card("gitee"))

    host_roles = frozenset({"admin", "owner"})
    admin_roles = frozenset({"admin", "owner"})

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
        role = str(res.get("role") or "").lower()
        try:
            lvl = int(res.get("access_level") or 0)
        except (TypeError, ValueError):
            lvl = 0
        perm = res.get("permission")
        allowed = (role in ("admin", "owner") or lvl >= self._ADMIN_ACCESS_LEVEL
                   or (isinstance(perm, dict) and bool(perm.get("admin"))))
        return {"state": "allowed" if allowed else "denied",
                "role": role or ("admin" if allowed else ""),
                "access_level": lvl,
                "reason": "admin" if allowed else "not_repo_admin",
                "upstream_status": 200}

    def get_collaborator_permission(self, api_token, owner, repo, username):
        data = self._http("GET", f"/repos/{owner}/{repo}", api_token)
        perm = (data or {}).get("permission") or {}
        if not isinstance(perm, dict):
            perm = {}
        if perm.get("admin"):
            return {"permission": perm, "role": "admin", "access_level": self._ADMIN_ACCESS_LEVEL}
        if perm.get("push"):
            return {"permission": perm, "role": "developer", "access_level": self._DEVELOPER_ACCESS_LEVEL}
        if perm.get("pull"):
            return {"permission": perm, "role": "read", "access_level": self._READ_ACCESS_LEVEL}
        return {"permission": perm, "role": "read", "access_level": self._READ_ACCESS_LEVEL}

    def fetch_archive(self, owner, repo, branch="", token=""):
        return {"ok": False, "unsupported": True,
                "error": "该平台暂不支持来源归档读取: gitee"}

    def list_create_spaces(self, api_token: str) -> "list[dict]":
        try:
            rows = self._http("GET", "/user/orgs?per_page=100", api_token)
        except Exception as e:
            log.warning(f"gitee list_create_spaces failed: {e}")
            return []
        out: list[dict] = []
        for org in rows if isinstance(rows, list) else []:
            if not isinstance(org, dict):
                continue
            path = str(org.get("login") or org.get("path") or "")
            if path:
                out.append({"path": path, "name": str(org.get("name") or path),
                            "kind": "org"})
        return out

    def resolve_namespace(self, api_token: str, owner: str) -> "dict | None":
        if not owner:
            return None
        try:
            org = self._http("GET", f"/orgs/{owner}", api_token)
        except Exception as e:
            log.debug(f"gitee namespace lookup failed ({owner}): {e}")
            return None
        if isinstance(org, dict) and str(org.get("login") or "").lower() == owner.lower():
            try:
                return {"id": int(org.get("id") or 0),
                        "path": str(org.get("login") or owner)}
            except Exception:
                return None
        return None