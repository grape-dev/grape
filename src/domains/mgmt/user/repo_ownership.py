import logging
import os
import threading
import time

from fastapi import HTTPException

from src.api.deps import get_user_token_for
from src.api.oauth_token import _is_token_error, raise_reauth_required, with_oauth_token
from src.domains.mgmt.auth.audit import log_audit

log = logging.getLogger("src.domains.mgmt.routes.repos")


_VCS_PASS = "pass"
_VCS_DENY = "deny"
_VCS_UNKNOWN = "unknown"

REPO_CLAIM_PROBE_RATE_LIMITED = "REPO_CLAIM_PROBE_RATE_LIMITED"
REPO_CLAIM_PROBE_UNAVAILABLE = "REPO_CLAIM_PROBE_UNAVAILABLE"


def _probe_vcs_maintainer(user: dict, provider: str, owner: str,
                          repo_name: str, *, require_admin: bool = False) -> dict:
    from src.domains.mgmt.user.repo_manager import (
        _PermissionProbeError, vcs_user_login, vcs_user_permission)
    from src.domains.runtime.public import get_platform_card

    _pc = get_platform_card(provider)
    _pname = ((_pc.name if _pc is not None else "") or provider or "")
    _uid = str((user or {}).get("id") or "")

    def _attempt(token: str) -> dict:
        res = {"state": _VCS_UNKNOWN, "role": "", "reason": "", "exc": None,
               "credential_used": ""}

        def _done():
            if getattr(token, "_pat_fb_ok", False):
                res["credential_used"] = "oauth_fallback"
            else:
                res["credential_used"] = str(getattr(token, "credential_kind", "") or "oauth")
            return res

        try:
            _login = vcs_user_login(provider, token)
        except _PermissionProbeError as _rl:
            res["reason"] = str(getattr(_rl, "reason", "rate_limited") or "rate_limited")
            return _done()
        except HTTPException as _he:
            res["reason"] = ("no_credential" if _he.status_code in (401, 403)
                             else ("rate_limited" if _he.status_code == 429
                                   else "upstream_error"))
            res["exc"] = _he
            return _done()
        except Exception as _e:
            if _is_token_error(_e):
                raise
            res["reason"] = "upstream_error"
            log.debug(f"vcs maintainer probe: login failed ({provider}): {_e}")
            return _done()
        if not _login:
            res["reason"] = "no_identity"
            return _done()
        if _login == owner:
            res["state"], res["role"] = _VCS_PASS, "owner"
            return _done()
        try:
            _perm = vcs_user_permission(provider, token, owner, repo_name, _login)
        except _PermissionProbeError as _rl:
            res["reason"] = str(getattr(_rl, "reason", "rate_limited") or "rate_limited")
            return _done()
        except HTTPException as _he:
            res["reason"] = ("no_credential" if _he.status_code in (401, 403)
                             else ("rate_limited" if _he.status_code == 429
                                   else "upstream_error"))
            res["exc"] = _he
            return _done()
        except Exception as _e:
            if _is_token_error(_e):
                raise
            res["reason"] = "upstream_error"
            log.debug(f"vcs maintainer probe: permission failed ({provider}): {_e}")
            return _done()
        if not _perm:
            res["reason"] = "no_permission_data"
            return _done()
        res["role"] = str(_perm.get("role") or "")
        _role = res["role"].lower()
        try:
            _lvl = int(_perm.get("access_level") or 0)
        except (TypeError, ValueError):
            _lvl = 0
        _is_admin = _role in ("admin", "owner") or _lvl >= 50
        _ok = _is_admin if require_admin else bool(_perm.get("is_maintainer"))
        res["state"] = _VCS_PASS if _ok else _VCS_DENY
        return _done()

    out = {"state": _VCS_UNKNOWN, "role": "", "reason": "no_credential",
           "provider_name": _pname, "exc": None, "credential_used": ""}
    _source = "-"
    _tokens: list[tuple[str, str]] = []

    def _log_probe() -> None:
        log.info(
            "vcs.maintainer.probe provider=%s owner=%s repo=%s user_id=%s "
            "state=%s role=%s reason=%s source=%s",
            provider or "-", owner or "-", repo_name or "-", _uid or "-",
            out["state"], out["role"] or "-", out["reason"] or "-", _source)

    try:
        _r = with_oauth_token(user, provider, _attempt)
    except _PermissionProbeError as _rl:
        out["reason"] = str(getattr(_rl, "reason", "rate_limited") or "rate_limited")
        _log_probe()
        return out
    except HTTPException as _he:
        out["exc"] = _he
        out["reason"] = ("no_credential" if _he.status_code in (401, 403)
                         else "upstream_error")
        out["provider_name"] = _pname
        _log_probe()
        return out
    except Exception as _e:
        log.debug(f"vcs maintainer probe: oauth token unavailable ({provider}): {_e}")
    else:
        if _r:
            out.update({k: v for k, v in _r.items()})
            out["provider_name"] = _pname
            _source = str(out.get("credential_used") or "oauth")
            if out["state"] != _VCS_UNKNOWN or out["reason"] == "rate_limited":
                _log_probe()
                return out

    try:
        _pat = get_user_token_for(str((user or {}).get("username") or ""),
                                  user_id=_uid, provider=provider)
        if _pat:
            _tokens.append((str(getattr(_pat, "credential_kind", "") or "pat"), _pat))
    except Exception as _e:
        log.debug(f"vcs maintainer probe: pat unavailable ({provider}): {_e}")

    for _src, _tok in _tokens:
        try:
            _r = _attempt(_tok)
        except Exception as _e:
            if not _is_token_error(_e):
                raise
            try:
                raise_reauth_required(provider)
            except HTTPException as _he:
                out.update({"state": _VCS_UNKNOWN, "role": "", "reason": "no_credential",
                            "provider_name": _pname, "exc": _he})
                _source = _src
                break
        out.update({k: v for k, v in _r.items()})
        out["provider_name"] = _pname
        _source = str(out.get("credential_used") or _src)
        if _r["state"] != _VCS_UNKNOWN or _r["reason"] == "rate_limited":
            break
    _log_probe()
    return out


_VCS_TIER_OFF_VALUES = frozenset({"0", "false", "no", "off"})


def _vcs_tier_enabled() -> bool:
    return str(os.environ.get("GRAPE_REPO_TAKEOVER_VCS_TIER", "1")).strip().lower() \
        not in _VCS_TIER_OFF_VALUES


def _parse_repo_key_for_probe(repo_key: str) -> "tuple[str, str, str]":
    from src.kernel.repo_key import parse_repo_key

    try:
        provider, owner, repo = parse_repo_key(str(repo_key or ""))
    except Exception as _e:
        log.debug(f"repo_key parse failed ({repo_key}): {_e}")
        return "", "", ""
    return provider or "", owner or "", repo or ""


def _audit_repo_takeover(repo_key: str, row: dict, new_uid: str, *,
                         tier: str, vcs_role: str = "",
                         vcs_tier_enabled: bool | None = None) -> None:
    try:
        _detail = {
            "repo_key": repo_key, "tier": tier,
            "old_host_user_id": str(row.get("host_user_id") or ""),
            "new_host_user_id": new_uid, "vcs_role": vcs_role or "",
        }
        if vcs_tier_enabled is not None:
            _detail["vcs_tier_enabled"] = bool(vcs_tier_enabled)
        log_audit("repos_host_takeover", detail=_detail)
    except Exception as _ae:
        log.warning(f"repo takeover audit failed ({repo_key}): {_ae}")


def _audit_probe_backfill(repo_key: str, provider: str, hook_id: int) -> None:
    try:
        log_audit("repos_webhook_backfill", detail={
            "repo_key": repo_key, "provider": provider, "hook_id": int(hook_id or 0),
            "source": "probe", "secret": "kept",
        })
    except Exception as _ae:
        log.warning(f"probe backfill audit failed ({repo_key}): {_ae}")


def _recorded_ownership(user: dict, repo_key: str) -> dict:
    out = {"ok": True, "row": {}, "uid": str((user or {}).get("id") or ""),
           "cands": [], "lookup_failed": False, "is_org_admin": False}
    try:
        from src.domains.mgmt.user.db import get_managed_repo_owner_row_strict
        out["row"] = get_managed_repo_owner_row_strict(repo_key) or {}
    except Exception as _e:
        log.warning(f"recorded ownership: row lookup failed ({repo_key}): {_e}")
        out["ok"] = False
        return out
    if not out["uid"]:
        out["ok"] = False
        return out
    from src.domains.mgmt.user.org_db import get_member_role, get_org_ids_by_repo_key

    _row_org = str(out["row"].get("org_id") or "").strip()
    if _row_org:
        out["cands"].append(_row_org)
    try:
        out["cands"].extend(_lookup_org_ids_for_repo(repo_key))
    except Exception as _e:
        out["lookup_failed"] = True
        log.warning(f"recorded ownership: org_repo_key lookup failed ({repo_key}): {_e}")
    for _oid in out["cands"]:
        try:
            if get_member_role(out["uid"], _oid) in ("owner", "admin"):
                out["is_org_admin"] = True
                break
        except Exception as _e:
            log.debug(f"recorded ownership: member role failed ({_oid}): {_e}")
    return out


def _repo_takeover_override(user: dict, repo_key: str, *,
                            allow_vcs_tier: bool = True) -> bool:
    try:
        rec = _recorded_ownership(user, repo_key)
        if not rec["ok"]:
            return False
        if rec["is_org_admin"]:
            _audit_repo_takeover(repo_key, rec["row"], rec["uid"], tier="org_admin")
            return True
        if rec["cands"] or rec["lookup_failed"]:
            return False
        if not allow_vcs_tier or not _vcs_tier_enabled():
            return False
        _probe = _probe_vcs_maintainer(
            user, *_parse_repo_key_for_probe(repo_key), require_admin=True)
        if _probe.get("exc") is not None:
            raise _probe["exc"]
        if _probe["state"] == _VCS_PASS:
            _audit_repo_takeover(repo_key, rec["row"], rec["uid"], tier="vcs_maintainer",
                                 vcs_role=_probe["role"] or "",
                                 vcs_tier_enabled=True)
            return True
        if _probe["state"] == _VCS_UNKNOWN and _probe_unknown_is_retryable(_probe):
            _raise_probe_indeterminate(_probe, repo_key)
        return False
    except HTTPException:
        raise
    except Exception as e:
        log.warning(f"org admin override check failed ({repo_key}): {e}")
        return False


def _claim_allowed(user: dict, repo_key: str) -> bool:
    if str((user or {}).get("role") or "") == "admin" \
            or bool((user or {}).get("is_platform_admin")):
        return True
    rec = _recorded_ownership(user, repo_key)
    if rec["ok"] and rec["is_org_admin"]:
        log.info(f"repo claim via org admin: repo={repo_key} user_id={rec['uid']}")
        return True
    if not rec["ok"] or rec["cands"] or rec["lookup_failed"]:
        return False
    if not _vcs_tier_enabled():
        return False
    _probe = _probe_vcs_maintainer(user, *_parse_repo_key_for_probe(repo_key),
                                   require_admin=True)
    if _probe.get("exc") is not None:
        raise _probe["exc"]
    log.info(f"repo claim probe: repo={repo_key} user_id={rec['uid']} "
             f"state={_probe['state']} role={_probe['role'] or '-'} "
             f"reason={_probe['reason'] or '-'}")
    if _probe["state"] == _VCS_PASS:
        return True
    if _probe["state"] == _VCS_UNKNOWN and _probe_unknown_is_retryable(_probe):
        _raise_probe_indeterminate(_probe, repo_key)
    return False


def _raise_claim_forbidden(user: dict, repo_key: str) -> None:
    raise HTTPException(status_code=403, detail={
        "code": 403, "error_code": "REPO_CLAIM_FORBIDDEN",
        "message": "该仓库尚未登记托管人，认领需要你在这个仓库的上游平台拥有"
                   "仓库管理员或组织所有者（admin/owner）权限",
        "repo_key": repo_key,
    })


def _probe_unknown_is_retryable(probe: dict) -> bool:
    return str((probe or {}).get("reason") or "") != "no_credential"


def _raise_probe_indeterminate(probe: dict, repo_key: str) -> None:
    _reason = str((probe or {}).get("reason") or "unknown")
    if _reason == "rate_limited":
        raise HTTPException(status_code=429, detail={
            "code": 429,
            "error_code": REPO_CLAIM_PROBE_RATE_LIMITED,
            "message": "上游接口正在限流，暂时无法确认你的仓库权限，请稍后重试",
            "retryable": True,
            "reason": _reason,
            "repo_key": repo_key,
        })
    raise HTTPException(status_code=503, detail={
        "code": 503,
        "error_code": REPO_CLAIM_PROBE_UNAVAILABLE,
        "message": "暂时无法确认你的仓库权限，请稍后重试",
        "retryable": True,
        "reason": _reason,
        "repo_key": repo_key,
    })


def _host_failure_status(error_code: str) -> int:
    _code = str(error_code or "")
    if _code == "rate_limited":
        return 429
    if _code in _HOST_PERMISSION_CODES or _code in (
            "token_missing", "token_decrypt_failed", "token_rejected_upstream",
            "credential_invalid_auto_fixable", "permission_denied_user_action"):
        return 403
    if _code == "webhook_mismatch":
        return 409
    return 502


def _raise_host_failure(result: dict, error_code: str) -> None:
    _status = _host_failure_status(error_code)
    _detail = dict(result)
    _detail["code"] = _status
    _detail["error_code"] = str(error_code or "")
    raise HTTPException(status_code=_status, detail=_detail)


_HOST_PERMISSION_CODES = frozenset({
    "permission_denied", "webhook_permission_denied", "webhook_credential_expired",
    "webhook_permission_denied_owner",
})


def _lookup_org_ids_for_repo(repo_key: str) -> list[str]:
    from src.domains.mgmt.user import org_db
    fn = getattr(org_db, "get_org_ids_by_repo_key", None)
    if not callable(fn):
        return []
    return list(org_db.call_with_strict(fn, repo_key) or [])


def _org_owner_info(org_id: str, *, strict: bool = True) -> dict:
    if not org_id:
        return {}
    from src.domains.mgmt.user import org_db
    fn = getattr(org_db, "get_org_owner_info", None)
    if callable(fn):
        return org_db.call_with_strict(fn, org_id) or {}
    with org_db.db_lock:
        c = org_db.db.cursor()
        c.execute("SELECT id, owner_id, COALESCE(is_personal, 0) "
                  "FROM organization WHERE id=? LIMIT 1", (org_id,))
        row = c.fetchone()
    if not row:
        return {}
    return {"id": str(row[0] or ""), "owner_id": str(row[1] or ""),
            "is_personal": bool(row[2])}


# 兼容旧导入路径（实现已迁至 hosting_permission）。
def can_repair_hosting(*args, **kwargs):
    from src.domains.mgmt.user import hosting_permission as _hp
    return _hp.can_repair_hosting(*args, **kwargs)


def can_claim_orphan_hosting(*args, **kwargs):
    from src.domains.mgmt.user import hosting_permission as _hp
    return _hp.can_claim_orphan_hosting(*args, **kwargs)


def clear_upstream_repo_admin_cache() -> None:
    from src.domains.mgmt.user import hosting_permission as _hp
    _hp.clear_upstream_repo_admin_cache()
