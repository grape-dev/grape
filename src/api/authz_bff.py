"""BFF 侧授权数据客户端（配置页的数据来源）。

页面（浏览器）不直连 auth；由 grape 的 BFF 用**服务身份**调用 auth：
- 只封装配置面/解释面的读与写，不做判定（判定仍由 PEP 的 check 完成）；
- 失败一律抛 AuthzUnavailable，由路由映射 503（fail-closed）；
- 返回体原样透传，包含 `name_zh` / `reason_zh`，页面因此天然是中文。
"""

from __future__ import annotations

from src.api import authz_pep


def list_capabilities(domain: str = "") -> list[dict]:
    return authz_pep._get("/v1/capabilities", {"domain": domain}).get("items", [])


def list_roles(org_id: str = "") -> list[dict]:
    return authz_pep._get("/v1/roles", {"org_id": org_id}).get("items", [])


def list_bindings(scope_ref: str = "", subject_ref: str = "", limit: int = 200) -> list[dict]:
    return authz_pep._get("/v1/bindings", {
        "scope_ref": scope_ref, "subject_ref": subject_ref, "limit": limit,
    }).get("items", [])


def list_subjects(kind: str = "", q: str = "", limit: int = 200) -> list[dict]:
    return authz_pep._get("/v1/subjects", {"kind": kind, "q": q, "limit": limit}).get("items", [])


def upsert_subject(external_ref: str, kind: str = "human", op: str = "upsert") -> dict:
    return authz_pep._post("/v1/subjects/upsert", {
        "external_ref": external_ref, "kind": kind, "op": op,
    })


def grant(*, subject: str, bundle: str, scope: str,
          exclusions: list[str] | None = None, org_id: str = "",
          granted_by: str = "system",
          valid_until: float | None = None) -> dict:
    return authz_pep._post("/v1/bindings", {
        "op": "grant", "subject": subject, "bundle": bundle, "scope": scope,
        "exclusions": exclusions, "org_id": org_id, "granted_by": granted_by,
        "valid_until": valid_until,
    })


def revoke(*, subject: str, bundle: str, scope: str, org_id: str = "") -> dict:
    return authz_pep._post("/v1/bindings", {
        "op": "revoke", "subject": subject, "bundle": bundle, "scope": scope, "org_id": org_id,
    })


def get_org_default(org_id: str) -> dict:
    return authz_pep._get("/v1/org-default", {"org_id": org_id})


def set_org_default(org_id: str, mode: str) -> dict:
    return authz_pep._put("/v1/org-default", {"org_id": org_id, "mode": mode})


def get_decisions(*, scope: str = "", reason: str = "", subject_ref: str = "",
                  limit: int = 200) -> list[dict]:
    return authz_pep._get("/v1/decisions", {
        "scope": scope, "reason": reason, "subject_ref": subject_ref, "limit": limit,
    }).get("items", [])


def upsert_role(code: str, org_id: str = "", selector: dict | None = None,
                capabilities: list[str] | None = None) -> dict:
    return authz_pep._put(f"/v1/roles/{code}", {
        "code": code, "org_id": org_id, "selector": selector, "capabilities": capabilities,
    })


def delete_role(code: str, org_id: str = "") -> dict:
    suffix = f"?org_id={org_id}" if org_id else ""
    return authz_pep._delete(f"/v1/roles/{code}{suffix}")


def role_capabilities(code: str, org_id: str = "") -> dict:
    return authz_pep._get(f"/v1/roles/{code}/capabilities", {"org_id": org_id})


def get_effective(*, subject: str, capability: str, scope: str,
                  actor: str = "", credential_kind: str = "jwt", tier: str = "write") -> dict:
    return authz_pep._get("/v1/effective", {
        "subject": subject, "capability": capability, "scope": scope,
        "actor": actor, "credential_kind": credential_kind, "tier": tier,
    })