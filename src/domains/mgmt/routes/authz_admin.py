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


def _env_positive_int(name: str) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value > 0 else None


# <undecided: 需要绑定规模实测>；未配置时不设默认上限（None）。
ADMIN_BINDINGS_LIMIT = _env_positive_int("GRAPE_AUTHZ_ADMIN_BINDINGS_LIMIT")
# <undecided: 需要拒收原因分布实测>；未配置时不设 Top-N 截断。
ADMIN_DENY_REASON_TOP_N = _env_positive_int("GRAPE_AUTHZ_ADMIN_DENY_REASON_TOP_N")
# <undecided: 需要判定流水查询规模实测>；未配置时不设上限。
ADMIN_DECISIONS_MAX_LIMIT = _env_positive_int("GRAPE_AUTHZ_ADMIN_DECISIONS_MAX_LIMIT")


def _rows(sql: str, params: tuple = ()) -> list[dict]:
    from src.domains.authz import db

    return [dict(r) for r in db.conn().execute(sql, params).fetchall()]


def _mgmt_rows(sql: str, params: tuple = ()) -> list[dict]:
    from src.api.db_setup import db, db_lock

    with db_lock:
        cur = db.execute(sql, params)
        rows = cur.fetchall()
        cols = [str(d[0]) for d in (getattr(cur, "description", None) or [])]
    # SQLite with row_factory yields sqlite3.Row/dicts; MySQL yields plain tuples
    # whose cursor description carries the column names.
    out = []
    for row in rows:
        if isinstance(row, dict):
            out.append(dict(row))
        elif hasattr(row, "keys"):
            out.append(dict(row))
        elif cols:
            out.append(dict(zip(cols, row)))
        else:
            raise TypeError("cannot map DB row to dict without cursor description")
    return out


def _binding_labels(items: list[dict]) -> list[dict]:
    """给绑定补用户可读的主体名与业务场景（组织/仓库），保留原始 ref 供排查。"""
    uids: set[str] = set()
    kids: set[str] = set()
    oids: set[str] = set()
    for b in items:
        sub = str(b.get("subject_ref") or "")
        if sub.startswith("grape:"):
            uids.add(sub[6:])
        elif sub.startswith("key:"):
            kids.add(sub[4:])
        scope = str(b.get("scope_ref") or "")
        if scope.startswith("org:"):
            oids.add(scope[4:].split("/repo:", 1)[0])
    users: dict[str, dict] = {}
    keys: dict[str, dict] = {}
    orgs: dict[str, str] = {}
    try:
        if uids:
            ph = ",".join("?" * len(uids))
            for r in _mgmt_rows(
                    f"SELECT id, username, nickname FROM grape_accounts WHERE id IN ({ph})",
                    tuple(uids)):
                users[str(r.get("id"))] = r
    except Exception:  # noqa: BLE001
        users = {}
    if kids:
        ph = ",".join("?" * len(kids))
        try:
            for r in _mgmt_rows(f"SELECT id, name, user_id FROM api_tokens WHERE id IN ({ph})", tuple(kids)):
                keys[str(r.get("id"))] = r
        except Exception:  # noqa: BLE001
            keys = {}
    try:
        if oids:
            ph = ",".join("?" * len(oids))
            for r in _mgmt_rows(
                    f"SELECT id, name FROM organization WHERE id IN ({ph})", tuple(oids)):
                orgs[str(r.get("id"))] = str(r.get("name") or "")
    except Exception:  # noqa: BLE001
        orgs = {}
    for b in items:
        sub = str(b.get("subject_ref") or "")
        scope = str(b.get("scope_ref") or "")
        org_id = scope[4:].split("/repo:", 1)[0] if scope.startswith("org:") else ""
        repo = scope.split("/repo:", 1)[1] if "/repo:" in scope else ""
        if sub.startswith("grape:"):
            u = users.get(sub[6:]) or {}
            b["subject_kind"] = "user"
            b["subject_username"] = str(u.get("username") or "")
            b["subject_name"] = str(u.get("nickname") or u.get("username") or sub[6:])
            b["subject_label"] = b["subject_name"]
        elif sub.startswith("key:"):
            k = keys.get(sub[4:]) or {}
            b["subject_kind"] = "api_key"
            b["subject_name"] = str(k.get("name") or sub[4:])
            b["subject_label"] = "API Key · " + b["subject_name"]
        elif sub.startswith("agent:"):
            b["subject_kind"] = "agent"
            b["subject_name"] = sub[6:]
            b["subject_label"] = sub[6:] or "Agent"
        elif sub.startswith("admin:"):
            b["subject_kind"] = "admin"
            b["subject_name"] = sub[6:]
            b["subject_label"] = sub
        else:
            b["subject_kind"] = "other"
            b["subject_name"] = sub
            b["subject_label"] = sub
        b["scope_org"] = orgs.get(org_id, org_id)
        b["scope_repo"] = repo
        b["scope_kind"] = "platform" if scope == "platform" else ("repo" if repo else ("org" if org_id else "other"))
        b["scope_label"] = scope
    return items


@router.get("/overview")
def overview(user: dict = Depends(require_admin)):
    caps = _rows("SELECT COUNT(*) AS n FROM grape_t_auth_capability WHERE domain <> 'platform'")[0]["n"]
    bundles = _rows("SELECT COUNT(*) AS n FROM grape_t_auth_bundle WHERE code NOT LIKE 'platform-%'")[0]["n"]
    active = _rows(
        "SELECT COUNT(*) AS n FROM grape_t_auth_binding b"
        " JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
        " WHERE b.status='active' AND b.scope_ref <> 'platform' AND u.code NOT LIKE 'platform-%'"
    )[0]["n"]
    subjects = _rows("SELECT COUNT(*) AS n FROM grape_t_auth_subject WHERE status='active'")[0]["n"]
    return {
        "mode": os.environ.get("GRAPE_AUTHZ_MODE", "off"),
        "global_pep": os.environ.get("GRAPE_AUTHZ_GLOBAL", ""),
        "enforce_modules": [m.strip() for m in
                            os.environ.get("GRAPE_AUTHZ_ENFORCE_MODULES", "").split(",") if m.strip()],
        "capabilities": caps, "bundles": bundles, "active_bindings": active, "active_subjects": subjects,
    }


@router.get("/vcs-sync/status")
def vcs_sync_status(user: dict = Depends(require_admin)):
    from src.domains.authz.vcs_role_sync import enforce_gate, sync_status

    status = sync_status()
    return {"status": status, "gate": enforce_gate(status)}


@router.get("/capabilities")
def capabilities(domain: str = "", include_platform: bool = False,
                 user: dict = Depends(require_admin)):
    items = authz_local.list_capabilities(domain)
    if not include_platform:
        items = [c for c in items if str(c.get("domain") or "") != "platform"]
    return {"items": items}


@router.get("/roles")
def roles(org_id: str = "", include_platform: bool = False,
          user: dict = Depends(require_admin)):
    items = authz_local.list_roles(org_id)
    if not include_platform:
        items = [r for r in items if not str(r.get("code") or "").startswith("platform-")]
    return {"items": items}


@router.get("/bindings")
def bindings(scope_ref: str = "", subject_ref: str = "", status: str = "",
             include_platform: bool = False, user: dict = Depends(require_admin)):
    items = authz_local.list_bindings(scope_ref, subject_ref, limit=ADMIN_BINDINGS_LIMIT,
                                        with_capabilities=True)
    if status:
        items = [i for i in items if str(i.get("status") or "") == status]
    if not include_platform:
        items = [i for i in items
                 if str(i.get("scope_ref") or "") != "platform"
                 and not str(i.get("bundle_code") or "").startswith("platform-")]
    return {"items": _binding_labels(items)}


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
        "SELECT b.bundle_id, b.capability_code FROM grape_t_auth_bundle_capability b"
        " LEFT JOIN grape_t_auth_capability c ON c.code=b.capability_code"
        " WHERE c.code IS NULL"
    )
    return {"duplicate_active_bindings": duplicates, "unknown_bundle_capabilities": unknown}


@router.get("/metrics")
def metrics(user: dict = Depends(require_admin)):
    from src.api.authz_global import KNOWN_CODES, build_registry
    from src.api.grape_server import app

    entries = build_registry(app)
    by_reason_sql = (
        "SELECT reason, COUNT(*) AS n FROM grape_t_auth_decision_log"
        " WHERE allow=0 GROUP BY reason ORDER BY n DESC"
    )
    if ADMIN_DENY_REASON_TOP_N is not None:
        by_reason = _rows(by_reason_sql + " LIMIT ?", (int(ADMIN_DENY_REASON_TOP_N),))
    else:
        by_reason = _rows(by_reason_sql)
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
              limit: int | None = None, user: dict = Depends(require_admin)):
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
    if limit is not None:
        cap = ADMIN_DECISIONS_MAX_LIMIT
        cap = int(cap) if cap is not None else int(limit)
        sql += " ORDER BY ts DESC LIMIT ?"
        params.append(max(1, min(int(limit), cap)))
    else:
        sql += " ORDER BY ts DESC"
    items = _rows(sql, tuple(params))
    return {"items": items, "count": len(items), "note": "subject_id only; no names or credentials"}


@router.get("/check")
def check(subject: str = "", capability: str = "", scope: str = "",
          user: dict = Depends(require_admin)):
    if not subject or not capability or not scope:
        return {"allow": False, "reason": "PARAM_MISSING", "matched": ""}
    return authz_local.get_effective(subject=subject, capability=capability, scope=scope)