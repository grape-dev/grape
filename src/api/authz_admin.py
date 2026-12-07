"""admin 只读权限总览：谁（human/agent/service）在哪个 scope 拿了哪个包。

边界：
- 只读；鉴权用 admin JWT，判定点用 platform scope（platform.audit.read）；
- 数据由 mgmt 经 BFF 从 auth 取三个只读面后在内存 join，auth 不感知 admin 页面；
- 403 = 判定拒绝；503 = auth 不可用；不许用空表冒充成功。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from src.api import authz_bff
from src.api.authz_pep import AuthzUnavailable
from src.api.authz_pep_guard import guard_scope
from src.api.deps import require_admin

router = APIRouter(prefix="/api/admin/authz", tags=["admin-authz"])

_KINDS = {"human", "agent", "service"}


def _run(fn):
    try:
        return fn()
    except HTTPException:
        raise
    except AuthzUnavailable as exc:
        return JSONResponse(status_code=503, content={
            "error_code": "AUTHZ_UNAVAILABLE", "message": str(exc)[:200],
        })
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"error_code": str(exc)[:120]})


@router.get("/overview")
def overview(org: str = "", q: str = "", kind: str = "",
             admin: dict = Depends(require_admin)):
    def run():
        if kind and kind not in _KINDS:
            raise ValueError("INVALID_KIND")
        guard_scope({"id": admin.get("id"), "auth_type": "admin"},
                    "platform.audit.read", "platform")
        subjects = authz_bff.list_subjects()
        bindings = authz_bff.list_bindings()
        roles = authz_bff.list_roles(org)
        capabilities = authz_bff.list_capabilities()
        names = {r["code"]: (r.get("name_zh") or r["code"]) for r in roles}

        needle = q.strip().lower()
        org_ref = f"org:{org}" if org else ""
        by_subject: dict[str, list[dict]] = {}
        for b in bindings:
            by_subject.setdefault(b["subject_ref"], []).append(b)

        items = []
        for s in subjects:
            if kind and s.get("kind") != kind:
                continue
            grants = []
            for b in by_subject.get(s["external_ref"], []):
                scope = b.get("scope_ref", "")
                if org_ref and not (scope == org_ref or scope.startswith(org_ref + "/")):
                    continue
                grants.append({
                    "bundle": b["bundle_code"],
                    "bundle_name_zh": names.get(b["bundle_code"], b["bundle_code"]),
                    "scope": scope,
                    "status": b.get("status", ""),
                    "valid_until": b.get("valid_until"),
                })
            if org_ref and not grants:
                continue
            hay = " ".join([s["external_ref"],
                            *[g["bundle"] for g in grants],
                            *[g["scope"] for g in grants]]).lower()
            if needle and needle not in hay:
                continue
            items.append({
                "subject": s["external_ref"], "kind": s.get("kind", ""),
                "status": s.get("status", ""), "grants": grants,
            })

        return {
            "items": items,
            "total": len(items),
            "bindings": len(bindings),
            "capabilities": len(capabilities),
            "bundles": len(roles),
        }

    return _run(run)