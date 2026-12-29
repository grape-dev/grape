from __future__ import annotations

from src.kernel.config import log

from .base import GenericVcsProvider, _require_card


class GiteeProvider(GenericVcsProvider):

    supports_fetch_archive = False
    supports_permission_probe = True
    permission_probe_returns_role_dict = True
    collaborator_family = "gitee_generic"

    def __init__(self):
        super().__init__(_require_card("gitee"))

    def get_collaborator_permission(self, api_token, owner, repo, username):
        data = self._http("GET", f"/repos/{owner}/{repo}", api_token)
        perm = (data or {}).get("permission") or {}
        if not isinstance(perm, dict):
            perm = {}
        if perm.get("admin"):
            return {"permission": perm, "role": "admin", "access_level": 50}
        if perm.get("push"):
            return {"permission": perm, "role": "developer", "access_level": 30}
        if perm.get("pull"):
            return {"permission": perm, "role": "read", "access_level": 20}
        return {"permission": perm, "role": "read", "access_level": 20}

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