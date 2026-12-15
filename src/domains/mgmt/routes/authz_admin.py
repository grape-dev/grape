"""ADMIN-01：/admin 权限管理只读接口。

只做观测：不写 auth 表、不改 mode/enforce、不触发判定变更。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from fastapi import APIRouter, Depends

from src.api import authz_local
from src.api.deps import require_admin

router = APIRouter(prefix="/api/admin/authz", tags=["admin-authz"])
_ALLOWLIST = Path(__file__).resolve().parents[4] / "configs" / "authz-shadow-allowlist.json"


def _rows(sql: str, params: tuple = ()) -> list[dict]:
    from src.domains.authz import db

    return [dict(r) for r in db.conn().execute(sql, params).fetchall()]


@router.get("/overview")
def overview(user: dict = Depends(require_admin)):
    caps = _rows("SELECT COUNT(*) AS n FROM grape_t_auth_capability")[0]["n"]
    bundles = _rows("SELECT COUNT(*) AS n FROM grape_t_auth_bundle")[0]["n"]
    active = _rows("SELECT COUNT(*) AS n FROM grape_t_auth_binding WHERE status='active'")[0]["n"]
    subjects = _rows("SELECT COUNT(*) AS n FROM grape_t_auth_subject WHERE status='active'")[0]["n"]
    return {
        "mode": os.environ.get("GRAPE_AUTHZ_MODE", "off"),
        "global_pep": os.environ.get("GRAPE_AUTHZ_GLOBAL", ""),
        "enforce_modules": [m.strip() for m in
                            os.environ.get("GRAPE_AUTHZ_ENFORCE_MODULES", "").split(",") if m.strip()],
        "capabilities": caps, "bundles": bundles, "active_bindings": active, "active_subjects": subjects,
    }


@router.get("/capabilities")
def capabilities(domain: str = "", user: dict = Depends(require_admin)):
    return {"items": authz_local.list_capabilities(domain)}


@router.get("/roles")
def roles(org_id: str = "", user: dict = Depends(require_admin)):
    return {"items": authz_local.list_roles(org_id)}


@router.get("/bindings")
def bindings(scope_ref: str = "", subject_ref: str = "", status: str = "", user: dict = Depends(require_admin)):
    items = authz_local.list_bindings(scope_ref, subject_ref, limit=1000)
    if status:
        items = [i for i in items if str(i.get("status") or "") == status]
    return {"items": items}


@router.get("/config")
def config(user: dict = Depends(require_admin)):
    allowlist: list = []
    try:
        if _ALLOWLIST.exists():
            allowlist = (json.loads(_ALLOWLIST.read_text(encoding="utf-8")) or {}).get("modules") or []
    except Exception:  # noqa: BLE001 - 只读端点不能因坏文件 500
        allowlist = []
    return {
        "mode": os.environ.get("GRAPE_AUTHZ_MODE", "off"),
        "enforce_modules": [m.strip() for m in
                            os.environ.get("GRAPE_AUTHZ_ENFORCE_MODULES", "").split(",") if m.strip()],
        "global_pep": os.environ.get("GRAPE_AUTHZ_GLOBAL", ""),
        "shadow_allowlist": allowlist,
        "source": "env + configs/authz-shadow-allowlist.json",
        "restart_required": True,
    }


@router.get("/diagnostics")
def diagnostics(user: dict = Depends(require_admin)):
    duplicates = _rows(
        "SELECT subject_id, scope_ref, bundle_id, COUNT(*) AS n"
        " FROM grape_t_auth_binding WHERE status='active'"
        " GROUP BY subject_id, scope_ref, bundle_id HAVING COUNT(*) > 1"
    )
    unknown = _rows(
        "SELECT b.id, b.capability_code FROM grape_t_auth_bundle_capability b"
        " LEFT JOIN grape_t_auth_capability c ON c.code=b.capability_code"
        " WHERE c.code IS NULL"
    )
    return {"duplicate_active_bindings": duplicates, "unknown_bundle_capabilities": unknown}


@router.get("/metrics")
def metrics(user: dict = Depends(require_admin)):
    from src.api.authz_global import KNOWN_CODES, build_registry
    from src.api.grape_server import app

    entries = build_registry(app)
    by_reason = _rows(
        "SELECT reason, COUNT(*) AS n FROM grape_t_auth_decision_log"
        " WHERE allow=0 GROUP BY reason ORDER BY n DESC LIMIT 20"
    )
    by_module = _rows(
        "SELECT SUBSTR(capability, 1, INSTR(capability, '.') - 1) AS domain,"
        " COUNT(*) AS n FROM grape_t_auth_decision_log GROUP BY domain"
    )
    return {
        "decisions_total": sum(int(r.get("n") or 0) for r in _rows(
            "SELECT COUNT(*) AS n FROM grape_t_auth_decision_log")),
        "deny_by_reason": by_reason,
        "by_domain": by_module,
        "unmapped_routes": sum(1 for e in entries if e.capability not in KNOWN_CODES),
        "enforce_modules": [m.strip() for m in
                            os.environ.get("GRAPE_AUTHZ_ENFORCE_MODULES", "").split(",") if m.strip()],
    }


@router.get("/decisions")
def decisions(since: float = 0, until: float = 0, scope: str = "", subject: str = "",
              limit: int = 500, user: dict = Depends(require_admin)):
    sql = ("SELECT ts, subject_id, capability, scope_ref, allow, reason, matched"
           " FROM grape_t_auth_decision_log WHERE 1=1")
    params: list = []
    if since:
        sql += " AND ts>=?"
        params.append(float(since))
    if until:
        sql += " AND ts<=?"
        params.append(float(until))
    if scope:
        sql += " AND scope_ref=?"
        params.append(scope)
    if subject:
        sql += " AND subject_id=?"
        params.append(subject)
    sql += " ORDER BY ts DESC LIMIT ?"
    params.append(max(1, min(int(limit), 5000)))
    items = _rows(sql, tuple(params))
    return {"items": items, "count": len(items), "note": "subject_id only; no names or credentials"}


@router.get("/check")
def check(subject: str = "", capability: str = "", scope: str = "",
          user: dict = Depends(require_admin)):
    if not subject or not capability or not scope:
        return {"allow": False, "reason": "PARAM_MISSING", "matched": ""}
    return authz_local.get_effective(subject=subject, capability=capability, scope=scope)