from src.kernel.audit.decorators import audited
import json
import os as _os_devbox
import secrets
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

# 纯 env：未设=None（禁用上限）；与 settings.py 同源 GRAPE_MAX_SANDBOXES_CAP
_devbox_sb_cap_raw = _os_devbox.environ.get("GRAPE_MAX_SANDBOXES_CAP")
_DEVBOX_MAX_SANDBOXES_CAP = int(_devbox_sb_cap_raw) if _devbox_sb_cap_raw else None  # None=禁用上限

from src.api.deps import TOKEN_TYPE_ADMIN, require_jwt_only, require_org_member_or_admin
from src.kernel.config import log
from src.kernel.env_values import env_float, env_int

router = APIRouter(tags=["devbox"])

_KEYS_PAGE_PATH = "/space/devbox/apikey"
_DEVBOX_API_URL = "https://devbox.developer.myhuaweicloud.com"


def _devbox_api_url() -> str:
    from src.domains.mgmt.user.db import get_meta_value
    return (get_meta_value("devbox_api_url") or "").strip() or _DEVBOX_API_URL


def _relay_base() -> str:
    from src.domains.mgmt.user.db import get_meta_value
    base = (get_meta_value("devbox_relay_url") or "").strip()
    if not base:
        raise HTTPException(status_code=404, detail={
            "code": 404, "message": "DevBox 自动接入未开放（管理员未配置平台来源）"})
    return base.rstrip("/")


def _get_ak_sk(user: dict) -> tuple:
    from src.domains.mgmt.user import db as user_db
    cred = user_db.get_credential(user["id"], "huawei_cloud") or {}
    ak = (cred.get("ak") or "").strip()
    sk = (cred.get("sk") or "").strip()
    if not ak or not sk:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "未找到 AK/SK，请先在 General Settings 配置"})
    return ak, sk


def _relay_request(method: str, path: str, ak: str, sk: str, body=None) -> dict:
    import urllib.request
    import urllib.error
    from src.domains.runtime.im.devstage_client import _build_auth_header
    url = _relay_base() + path
    auth, x_sdk_date, body_str = _build_auth_header(method, url, body, ak, sk)
    req = urllib.request.Request(
        url, data=body_str.encode("utf-8") if body_str else None, method=method,
        headers={"Content-Type": "application/json", "X-Sdk-Date": x_sdk_date,
                 "Authorization": auth})
    _t0 = time.monotonic()
    _status = None

    def _elapsed_ms() -> int:
        return int((time.monotonic() - _t0) * 1000)

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            _status = getattr(resp, "getcode", lambda: None)()
            raw = json.loads(resp.read().decode("utf-8"))
        log.info(f"devbox relay {method} {path} -> {_status} ({_elapsed_ms()}ms)")
    except urllib.error.HTTPError as e:
        _status = int(e.code)
        try:
            raw = json.loads(e.read().decode("utf-8"))
        except Exception:
            log.warning(f"devbox relay {method} {path} -> HTTP {_status} "
                        f"unparseable body ({_elapsed_ms()}ms)")
            raise _RelayUpstreamError(502, {
                "code": 502, "message": f"DevBox 平台返回异常（HTTP {e.code}），请稍后重试；持续失败请联系管理员"},
                upstream_status=_status)
        log.warning(f"devbox relay {method} {path} -> HTTP {_status} "
                    f"json body ({_elapsed_ms()}ms)")
    except (urllib.error.URLError, TimeoutError) as e:
        log.warning(f"devbox relay {method} {path} failed "
                    f"({type(e).__name__}: {e}) ({_elapsed_ms()}ms)")
        raise _RelayUpstreamError(502, {
            "code": 502, "message": "无法连接 DevBox 平台，请稍后重试；持续失败请联系管理员检查网络/白名单"})
    if raw.get("error_code", "0000") != "0000":
        code, msg = raw.get("error_code", "?"), raw.get("error_msg", "")
        log.warning(f"devbox relay {method} {path} -> error_code={code} "
                    f"({_elapsed_ms()}ms)")
        if code in ("98310005", "HD.97420226"):
            raise _RelayUpstreamError(400, {
                "code": 400, "message": "AK/SK 验证失败，请检查 General Settings 中的配置"},
                upstream_status=_status)
        if code == "13002":
            raise _RelayUpstreamError(409, {
                "code": 409, "reason": REASON_CREDENTIAL_QUOTA_EXCEEDED,
                "message": "DevBox API Key 数量已达平台上限，无法自动换发；"
                           "请前往 DevBox API Key 控制台"
                           "删除不再使用的 API Key 后重试",
                "console_url": "https://devstation.connect.huaweicloud.com/space/devbox/apikey"},
                upstream_status=_status)
        raise _RelayUpstreamError(502, {
            "code": 502, "message": f"DevBox 平台返回错误 {code}：{msg}；请稍后重试，持续失败请联系管理员"},
            upstream_status=_status)
    return raw.get("result") or {}


class _RelayUpstreamError(HTTPException):

    def __init__(self, status_code: int, detail, upstream_status=None):
        super().__init__(status_code=status_code, detail=detail)
        self.upstream_status = int(upstream_status) if upstream_status else None


def _relay_delete_key(ak: str, sk: str, key_id: str) -> bool:
    try:
        _relay_request("DELETE", f"/open-api-public/v1/relay/api-keys/{key_id}", ak, sk)
        return True
    except _RelayUpstreamError as e:
        if e.upstream_status == 404:
            log.info(f"devbox: relay key already absent (id={key_id}), "
                     "treated as deleted (idempotent)")
            return True
        log.warning(f"devbox: relay key delete failed (id={key_id}, "
                    f"upstream={e.upstream_status})")
        return False
    except Exception as e:
        log.warning(f"devbox: relay key delete failed (id={key_id}): {e}")
        return False


def _mark_relay_key_reclaimed(*, provider_id: str = "", credential_id=0,
                              key_id: str = "") -> bool:
    from datetime import datetime, timezone
    from src.kernel.session_manager import db, db_lock
    pid = str(provider_id or "").strip()
    cid = int(credential_id or 0)
    if not pid and cid <= 0:
        return False
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        if not pid and cid > 0:
            from src.domains.mgmt.provider_credential_ref import (
                provider_binding_for_credential,
            )
            pid, _role = provider_binding_for_credential(c, cid)
        if not pid:
            return False
        c.execute("SELECT id, extra_config FROM grape_t_sandbox_provider_config "
                  "WHERE id=?", (pid,))
        row = c.fetchone()
        if not row:
            return False
        try:
            extra = json.loads(row[1]) if row[1] else {}
        except Exception:
            extra = {}
        if not isinstance(extra, dict):
            extra = {}
        cur = str(extra.get("relay_key_id") or "").strip()
        if key_id and cur and cur != str(key_id):
            return False
        extra["relay_key_id"] = ""
        extra["relay_key_reclaimed_id"] = str(key_id or "")
        extra["relay_key_reclaimed_at"] = now
        c.execute("UPDATE grape_t_sandbox_provider_config SET extra_config=?, updated_at=? "
                  "WHERE id=?", (json.dumps(extra, ensure_ascii=False), now, row[0]))
        db.commit()
    return True


def _existing_auto_credential_info(owner_name: str):
    from src.domains.runtime.public import active_sandbox_credential_ids
    ids = active_sandbox_credential_ids(owner_name, "devbox")
    if not ids:
        return None, ""
    for cid in ids:
        extra = _credential_provider_extra(cid)
        if not isinstance(extra, dict):
            continue
        if ((extra.get("relay_key_id") or "").strip()
                or extra.get("relay_key_reclaimed_at")):
            return cid, str(extra.get("relay_key_name") or "")
    return None, ""


def _existing_auto_credential(owner_name: str):
    return _existing_auto_credential_info(owner_name)[0]


from src.domains.mgmt import credential_source as _cred_src

SOURCE_EXISTING_KEY = _cred_src.SOURCE_EXISTING_KEY
SOURCE_AK_SK_EXCHANGE = _cred_src.SOURCE_AK_SK_EXCHANGE
SOURCE_MISSING = _cred_src.SOURCE_MISSING

REASON_CREDENTIAL_MISSING = _cred_src.REASON_CREDENTIAL_MISSING
REASON_API_KEY_MISSING = _cred_src.REASON_API_KEY_MISSING
REASON_AKSK_MISSING = "aksk_missing"
REASON_RELAY_UNAVAILABLE = "relay_unavailable"
REASON_PROVIDER_NOT_FOUND = _cred_src.REASON_PROVIDER_NOT_FOUND
REASON_REISSUE_REQUIRES_REVOKE = "reissue_requires_revoke"
REASON_CREDENTIAL_QUOTA_EXCEEDED = "credential_quota_exceeded"
REASON_REISSUE_IN_PROGRESS = "reissue_in_progress"
REASON_REISSUE_RATE_LIMITED = "reissue_rate_limited"
REASON_PLATFORM_UNSUPPORTED = "platform_not_supported"
DEVBOX_PLATFORM = "devbox"

_MISSING_MESSAGES = {
    REASON_CREDENTIAL_MISSING: "凭据引用已失效，请在凭据卡片重新生成；持续失败请联系管理员",
    REASON_API_KEY_MISSING: "凭据缺少可用的 API key，请在凭据卡片重新生成；持续失败请联系管理员",
    REASON_AKSK_MISSING: "未找到 AK/SK，请先在 General Settings 配置",
    REASON_RELAY_UNAVAILABLE: "DevBox 自动接入未开放或 relay 不可用，请联系管理员",
    REASON_REISSUE_REQUIRES_REVOKE: "旧 DevBox API key 未能回收，无法自动重新申请；"
                                     "请先吊销现有凭据（或到 DevBox 控制台清理旧 key）后重试",
    REASON_CREDENTIAL_QUOTA_EXCEEDED: "DevBox API key 数量已达平台上限，无法自动换发；"
                                      "请前往 DevBox API Key 控制台删除不再使用的 key 后重试",
    REASON_REISSUE_IN_PROGRESS: "换发/校验进行中，请稍候再试",
    REASON_REISSUE_RATE_LIMITED: "自动换发过于频繁，已暂停；请稍后重试或联系管理员",
}

_ADMIN_MESSAGES = {
    REASON_CREDENTIAL_MISSING: "Provider 凭据引用失效；请管理员在 Provider 配置中重新绑定凭据"
                                "（全局 Provider 不自动换发）",
    REASON_API_KEY_MISSING: "Provider 缺少 API key；请管理员在 Provider 配置中重新绑定 API key"
                            "（全局 Provider 不自动换发）",
}


def _missing_message(reason: str, scope: str = "") -> str:
    reason = str(reason or "")
    if str(scope or "") == "global" and reason in _ADMIN_MESSAGES:
        return _ADMIN_MESSAGES[reason]
    return _MISSING_MESSAGES.get(reason, "Provider 凭据引用失效，请重新绑定或换发凭据")

_REISSUE_COOLDOWN_S = 60.0
_REISSUE_MAX_PER_HOUR = 3
_REISSUE_STALE_S = 120.0
_REISSUE_LOCK = threading.RLock()


def reissue_cooldown_s() -> float:
    return env_float("DEVBOX_REISSUE_COOLDOWN_SEC", _REISSUE_COOLDOWN_S, minimum=1.0)


def reissue_max_per_hour() -> int:
    return env_int("DEVBOX_REISSUE_MAX_PER_HOUR", _REISSUE_MAX_PER_HOUR, minimum=1)


def reissue_stale_s() -> float:
    return env_float("DEVBOX_REISSUE_STALE_SEC", _REISSUE_STALE_S, minimum=1.0)


def _reissue_state_key(owner: str, scope: str) -> str:
    return f"devbox_reissue_state:{owner}:{scope or 'user'}"


def _read_reissue_state(owner: str, scope: str) -> dict:
    from src.domains.mgmt.user.db import get_meta_value
    raw = get_meta_value(_reissue_state_key(owner, scope))
    if not raw:
        return {}
    try:
        val = json.loads(raw)
    except Exception:
        return {}
    return val if isinstance(val, dict) else {}


def _write_reissue_state(owner: str, scope: str, state: dict) -> None:
    from src.domains.mgmt.user.db import set_meta_value
    set_meta_value(_reissue_state_key(owner, scope),
                   json.dumps(state, ensure_ascii=False))


@dataclass
class _ReissueGuardState:

    ok: bool = True


@contextmanager
def _reissue_guard(owner: str, scope: str):
    owner = str(owner or "")
    scope = str(scope or "user")
    now = time.time()
    with _REISSUE_LOCK:
        st = _read_reissue_state(owner, scope)
        started = float(st.get("started_at") or 0)
        if st.get("in_progress") and (now - started) < reissue_stale_s():
            raise HTTPException(status_code=409, detail={
                "code": 409, "reason": REASON_REISSUE_IN_PROGRESS,
                "message": _MISSING_MESSAGES[REASON_REISSUE_IN_PROGRESS]})
        last = float(st.get("last_completed_at") or 0)
        if last and (now - last) < reissue_cooldown_s():
            raise HTTPException(status_code=409, detail={
                "code": 409, "reason": REASON_REISSUE_IN_PROGRESS,
                "message": _MISSING_MESSAGES[REASON_REISSUE_IN_PROGRESS]})
        attempts = [float(t) for t in (st.get("attempts") or [])
                    if now - float(t) < 3600.0]
        if len(attempts) >= reissue_max_per_hour():
            try:
                from src.domains.mgmt.auth.audit import log_audit
                log_audit("devbox_reissue_rate_limited",
                          detail={"owner": owner, "scope": scope,
                                  "attempts": len(attempts)})
            except Exception as _ae:
                log.warning(f"devbox: reissue rate-limit audit failed owner={owner}: {_ae}")
            raise HTTPException(status_code=409, detail={
                "code": 409, "reason": REASON_REISSUE_RATE_LIMITED,
                "message": _MISSING_MESSAGES[REASON_REISSUE_RATE_LIMITED]})
        st.update({"in_progress": True, "started_at": now, "attempts": attempts})
        _write_reissue_state(owner, scope, st)
    port = _ReissueGuardState()
    try:
        yield port
    finally:
        with _REISSUE_LOCK:
            st = _read_reissue_state(owner, scope)
            attempts = [float(t) for t in (st.get("attempts") or [])
                        if time.time() - float(t) < 3600.0]
            attempts.append(time.time())
            _done = {"in_progress": False, "started_at": 0, "attempts": attempts}
            if port.ok:
                _done["last_completed_at"] = time.time()
            elif st.get("last_completed_at"):
                _done["last_completed_at"] = st.get("last_completed_at")
            st.update(_done)
            _write_reissue_state(owner, scope, st)


_MINT_LOCK_TTL_S = 180
_MINT_LOCK_WAIT_S = 45.0


def mint_lock_ttl_s() -> int:
    return env_int("DEVBOX_MINT_LOCK_TTL_SEC", _MINT_LOCK_TTL_S, minimum=1)


def mint_lock_wait_s() -> float:
    return env_float("DEVBOX_MINT_LOCK_WAIT_SEC", _MINT_LOCK_WAIT_S, minimum=1.0)


def _mint_lock_key(owner: str) -> str:
    return f"devbox-credential-mint:{str(owner or '').strip()}"


@contextmanager
def _mint_guard(owner: str):
    key = _mint_lock_key(owner)
    release = None
    try:
        from src.kernel.lock import acquire_lock_with_retry, release_lock
        acquired = acquire_lock_with_retry(
            key, ttl=mint_lock_ttl_s(), wait_seconds=mint_lock_wait_s(),
            interval=0.25, jitter_ratio=0.2)
        if not acquired:
            raise HTTPException(status_code=409, detail={
                "code": 409, "reason": REASON_REISSUE_IN_PROGRESS,
                "message": _MISSING_MESSAGES[REASON_REISSUE_IN_PROGRESS]})
        release = release_lock
    except HTTPException:
        raise
    except Exception as e:
        log.warning(f"devbox: mint lock unavailable for owner={owner!r}, "
                    f"continue without cross-process guard: {e}")
    try:
        yield
    finally:
        if release is not None:
            try:
                release(key)
            except Exception as _re:
                log.warning(f"devbox: mint lock release failed key={key}: {_re}")


def _recent_auto_credential(owner: str) -> tuple:
    try:
        if not _existing_auto_credential(owner):
            return None, ""
    except Exception as e:
        log.warning(f"devbox: recent credential probe failed owner={owner!r}: {e}")
        return None, ""
    return _existing_auto_credential_info(owner)


def _ak_sk_or_empty(user: dict) -> tuple:
    try:
        return _get_ak_sk(user)
    except HTTPException:
        return "", ""
    except Exception as e:
        log.warning(f"devbox: AK/SK read failed: {e}")
        return "", ""




def _credential_provider_extra(credential_id) -> dict:
    cid = int(credential_id or 0)
    if cid <= 0:
        return {}
    from src.domains.mgmt.provider_credential_ref import (
        provider_binding_for_credential,
    )
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        pid, role = provider_binding_for_credential(c, cid)
        if not pid:
            return {}
        if str(role or "") not in ("primary", "legacy"):
            return {}
        c.execute("SELECT extra_config FROM grape_t_sandbox_provider_config "
                  "WHERE id=?", (pid,))
        row = c.fetchone()
    raw = row[0] if row else None
    if not raw:
        return {}
    try:
        extra = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except Exception:
        return {}
    return extra if isinstance(extra, dict) else {}


def _credential_binding_role(credential_id) -> str:
    cid = int(credential_id or 0)
    if cid <= 0:
        return ""
    from src.domains.mgmt.provider_credential_ref import provider_binding_for_credential
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        pid, role = provider_binding_for_credential(db.cursor(), cid)
    return str(role or "") if pid else ""


def _validation_status_for_credential(credential_id) -> str:
    val = _provider_validation_for_credential(credential_id)
    return str(val.get("validation_status") or "")


def _purge_replaced_credential(credential_id) -> None:
    cid = int(credential_id or 0)
    if cid <= 0:
        return
    from src.kernel.session_manager import db, db_lock
    try:
        from src.domains.mgmt.provider_credential_ref import (
            provider_binding_rows_for_credential,
        )
        with db_lock:
            c = db.cursor()
            bindings = provider_binding_rows_for_credential(c, cid)
            pids = []
            for pid, role in bindings:
                if role in ("primary", "legacy"):
                    c.execute("SELECT COUNT(*) FROM grape_t_sandbox_provider_workers "
                              "WHERE provider_id=? AND credential_id<>?", (pid, cid))
                    if int(c.fetchone()[0] or 0) > 0:
                        c.execute("DELETE FROM grape_t_sandbox_provider_workers "
                                  "WHERE provider_id=? AND credential_id=?", (pid, cid))
                        continue
                    pids.append(pid)
                else:
                    c.execute("DELETE FROM grape_t_sandbox_provider_workers "
                              "WHERE provider_id=? AND credential_id=?", (pid, cid))
            for pid in pids:
                c.execute("DELETE FROM grape_t_engine_template_binding WHERE provider_id=?", (pid,))
                c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?", (pid,))
                c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
                c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            db.commit()
        for pid in pids:
            try:
                from src.domains.runtime.public import mark_cloud_sandboxes_orphaned_by_provider
                mark_cloud_sandboxes_orphaned_by_provider(pid)
            except Exception as _e:
                log.warning(f"devbox: mark sandboxes orphaned failed provider={pid}: {_e}")
    except Exception as e:
        log.warning(f"devbox: purge replaced credential rows failed cid={cid}: {e}")
    try:
        from src.domains.runtime.public import purge_runtime_credential
        purge_runtime_credential(str(cid))
    except Exception as e:
        log.warning(f"devbox: purge replaced credential row failed cid={cid}: {e}")








def _missing_payload(ref) -> tuple:
    reason = str(ref.reason or "")
    _scope = str(getattr(ref, "scope", "") or "")
    if reason == REASON_PROVIDER_NOT_FOUND:
        return 404, {"code": 404, "message": "Provider 不存在", "reason": reason}
    if reason == REASON_PLATFORM_UNSUPPORTED:
        return 400, {"code": 400, "message": "仅支持 DevBox 平台 Provider 重新校验",
                     "reason": reason}
    if reason == REASON_RELAY_UNAVAILABLE:
        return 404, {"code": 404, "message": _missing_message(reason, _scope),
                     "reason": reason}
    if reason == REASON_AKSK_MISSING:
        return 400, {"code": 400, "message": _missing_message(reason, _scope),
                     "reason": reason}
    return 409, {"code": 409,
                 "message": _missing_message(reason, _scope),
                 "reason": reason or REASON_CREDENTIAL_MISSING}


class DevBoxAutoCredBody(BaseModel):
    name: str = ""
    scope: str = "user"
    repo_key: str = ""
    max_sandboxes: int = 10


@router.get("/api/devbox/credentials/status", operation_id="devbox_credentials_status",
            summary="Check current user's existing auto-provisioned DevBox credential",
            description="Returns whether the current user already holds an active "
                        "auto-provisioned DevBox sandbox credential (one per user), "
                        "plus its id/name/scope for display. No secrets returned. "
                        "The UI uses this to show the existing credential instead "
                        "of the generation form.")
def devbox_credential_status(user: dict = Depends(require_jwt_only)):
    _relay_base()
    owner = user.get("username") or ""
    from src.domains.mgmt.routes import install as _install_routes
    try:
        pool_ok = _install_routes.install_pool_available()
    except Exception as _pe:
        log.warning(f"devbox: install pool check failed: {_pe}")
        pool_ok = False
    cid, relay_key_name = _quota_guard.existing_info(owner)
    if not cid:
        return {"exists": False, "credential": None,
                "auto_install_available": bool(pool_ok)}
    from src.domains.runtime.public import read_one_any
    name, scope = "", "user"
    try:
        row = read_one_any("runtime_credential_brief_by_id", (cid,))
        if row:
            name, scope = str(row[0] or ""), str(row[1] or "user")
    except Exception as e:
        log.warning(f"devbox: credential brief read failed (id={cid}): {e}")
    _val = _provider_validation_for_credential(cid)
    return {"exists": True, "credential": {
        "id": int(cid), "name": name, "scope": scope,
        "relay_key_name": relay_key_name or "",
        "validation_status": str(_val.get("validation_status") or ""),
        "validation_error": str(_val.get("validation_error") or ""),
        "validation_effective_state": str(_val.get("effective_state") or ""),
        "validation_reason": str(_val.get("reason") or "")},
        "auto_install_available": bool(pool_ok)}


@router.get("/api/devbox/credentials/install-status",
            operation_id="devbox_credentials_install_status",
            summary="Poll the current user's latest auto-install record state",
            description="Second-phase fourth-card polling: after POST /api/devbox/"
                        "credentials queues an install record, the UI polls this "
                        "endpoint for the record's lifecycle state (queued/"
                        "dispatched/succeeded/failed/aborted) plus failure_reason and "
                        "a log_excerpt tail when terminal. Owner-scoped: only the record's own user "
                        "can read it; no secrets returned.")
def devbox_credentials_install_status(user: dict = Depends(require_jwt_only)):
    _relay_base()
    owner = user.get("username") or ""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT r.id, r.status, r.device_name, r.failure_reason, "
                  "r.log_excerpt, h.name, r.credential_id FROM grape_t_install_records r "
                  "LEFT JOIN grape_t_install_hosts h ON h.id = r.host_id "
                  "WHERE r.owner_name=? ORDER BY r.id DESC LIMIT 1", (owner,))
        row = c.fetchone()
    if not row:
        return {"record": None}
    rid, status, device, reason, excerpt, host, cred_id = row
    cred_name = ""
    if cred_id:
        from src.domains.runtime import public as _rt_pub
        try:
            _brief = _rt_pub.read_one_any("runtime_credential_brief_by_id", (cred_id,))
            cred_name = (_brief[0] if _brief else "") or ""
        except Exception as e:
            log.warning(f"devbox: install-status cred join failed (id={cred_id}): {e}")
    _failed = status in ("failed", "aborted")
    _log = ""
    if _failed and excerpt:
        _lines = [ln for ln in str(excerpt).splitlines() if ln.strip()]
        _log = "\n".join(_lines[-8:])[:1200]
    return {"record": {"id": str(rid or ""), "status": str(status or ""),
                       "device_name": str(device or ""), "host_name": str(host or ""),
                       "credential_name": str(cred_name or ""),
                       "failure_reason": (str(reason or "") if _failed else ""),
                       "log_excerpt": _log}}


def _provider_row_for_credential(credential_id) -> tuple:
    cid = int(credential_id or 0)
    if cid <= 0:
        return None, {}
    from src.domains.mgmt.provider_credential_ref import resolve_provider_credential_id
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM grape_t_sandbox_provider_config "
                  "WHERE runtime_credential_id=? "
                  "UNION SELECT provider_id FROM grape_t_sandbox_provider_workers "
                  "WHERE credential_id=?", (cid, cid))
        candidates = [str(r[0]) for r in (c.fetchall() or []) if r and r[0]]
        for pid in candidates:
            if resolve_provider_credential_id(pid, cursor=c) != cid:
                continue
            c.execute("SELECT validation_status, validation_error "
                      "FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            row = c.fetchone()
            if row:
                return pid, {"validation_status": str(row[0] or ""),
                             "validation_error": str(row[1] or "")}
    return None, {}


def _provider_validation_for_credential(credential_id) -> dict:
    pid, _row = _provider_row_for_credential(credential_id)
    if not pid:
        return {}
    from src.domains.mgmt.provider_validation import read_states
    return (read_states([pid]) or {}).get(pid) or {}


def _queue_credential_validation(provider_id: str, credential_id: int,
                                 created_by: str = "") -> dict:
    pid = str(provider_id or "").strip()
    if not pid:
        return {"status": "", "job_id": "", "queued": False,
                "reason": "provider_registration_failed", "deduplicated": False}
    from src.domains.mgmt.public import requeue_provider_validation
    _info = requeue_provider_validation(
        pid, int(credential_id or 0), created_by=created_by) or {}
    return {"status": str(_info.get("status") or ""),
            "job_id": str(_info.get("job_id") or ""),
            "queued": bool(_info.get("queued")),
            "reason": str(_info.get("reason") or ""),
            "deduplicated": bool(_info.get("deduplicated"))}


class DevBoxCredentialCreateResponse(BaseModel):

    id: int = 0
    token: str = ""
    name: str = ""
    scope: str = ""
    relay_key_name: str = ""
    provider_id: str = ""
    reused: bool = False
    source: str = ""
    validation_status: str = ""
    validation_job_id: str = ""
    job_id: str = Field(
        default="",
        description="异步校验 Worker job id（与 validation_job_id 同值）；200 入队后用于轮询")
    status: str = Field(
        default="queued",
        description="校验任务状态（queued/running/valid/invalid/pending）")
    templates_detected: int = Field(
        default=0,
        deprecated=True,
        description="已废弃，下一版本（2.4.0）移除；过渡期固定返回 0（类型保持 int）。"
                    "原同步探活模板探测结果，现由 Worker validate_cred 异步回报，"
                    "请改读 validation_status / job_id")
    validation: dict = Field(default_factory=dict)
    install: dict = Field(default_factory=dict)


@router.post("/api/devbox/credentials", status_code=200,
             operation_id="devbox_credentials_auto_create",
             response_model=DevBoxCredentialCreateResponse,
             summary="Create DevBox sandbox credential via AK/SK auto-provision",
             description="Resolves the DevBox credential source for the current user: "
             "an already-bound DevBox API key is reused as-is; otherwise the user's "
             "Huawei Cloud AK/SK (from General Settings) is signed against the admin-"
             "configured relay endpoint to mint a new DevBox API key. The credential "
             "is stored with the standard sandbox credential chain (encrypted) and a "
             "validate_cred Worker job is queued. Returns 200 with validation pending (contract-stable): "
             "the control plane never calls the sandbox API. Limit: one auto-"
             "provisioned devbox credential per user; revoke first to regenerate. "
             "Relay keys are rolled back (deleted) if the credential cannot be "
             "stored. Contract: HTTP 200 + additive {job_id, status}; templates_detected "
             "is deprecated, always 0 (int), and removed in 2.4.0.")
@audited
def create_devbox_credential(body: DevBoxAutoCredBody,
                             user: dict = Depends(require_jwt_only)):
    _relay_base()
    owner = user.get("username") or ""

    _quota_guard.ensure_create_allowed(owner)

    ref = _credential_service.resolve(
        user=user, allow_exchange=True,
        exchange_spec={"name": body.name, "scope": body.scope,
                       "repo_key": body.repo_key, "max_sandboxes": body.max_sandboxes})
    if ref.source == SOURCE_MISSING:
        _status, _detail = _missing_payload(ref)
        raise HTTPException(status_code=_status, detail=_detail)

    if ref.source == SOURCE_EXISTING_KEY:
        validation_info = _credential_service.queue_validation(
            provider_id=ref.provider_id, credential_id=ref.credential_id, created_by=owner)
        return {
            "id": int(ref.credential_id or 0), "token": "", "name": "",
            "scope": ref.scope, "relay_key_name": "",
            "provider_id": str(ref.provider_id or ""), "reused": True, "source": ref.source,
            "validation_status": validation_info.get("status") or "",
            "validation_job_id": validation_info.get("job_id") or "",
            "job_id": str(validation_info.get("job_id") or ""),
            "status": str(validation_info.get("status") or "") or "queued",
            "templates_detected": 0,
            "validation": validation_info,
            "install": {"queued": False, "record_id": "", "host_name": "",
                        "reason": "reused_existing_credential"},
        }

    ex = ref.exchange or {}
    validation_info = ex.get("validation") or _credential_service.queue_validation(
        provider_id=str(ref.provider_id or ""),
        credential_id=int(ref.credential_id or 0), created_by=owner)

    install_info = {"queued": False, "record_id": "", "host_name": ""}
    try:
        from src.domains.mgmt.routes import install as _install_routes
        if _install_routes.install_pool_available():
            install_info.update(_install_routes._queue_install_record(
                owner_name=owner, credential_id=int(ref.credential_id or 0),
                token=ex.get("token") or ""))
            install_info["queued"] = True
        else:
            install_info["reason"] = "no healthy install host available"
    except HTTPException as _iq:
        install_info["reason"] = str(_iq.detail or "")
    except Exception as _iq_e:
        log.warning(f"devbox: auto install queue failed: {_iq_e}")
        install_info["reason"] = "auto install queue failed (credential kept)"

    return {
        "id": int(ref.credential_id or 0), "token": ex.get("token") or "",
        "name": ex.get("name") or "", "scope": ex.get("scope") or ref.scope,
        "relay_key_name": ex.get("relay_key_name") or "",
        "provider_id": str(ref.provider_id or ""), "reused": False, "source": ref.source,
        "validation_status": validation_info.get("status") or "",
        "validation_job_id": validation_info.get("job_id") or "",
        "job_id": str(validation_info.get("job_id") or ""),
        "status": str(validation_info.get("status") or "") or "queued",
        "templates_detected": 0,
        "validation": validation_info,
        "install": install_info,
    }


class DevBoxRevalidateBody(BaseModel):

    provider_id: str = ""
    credential_id: int = 0


@router.post("/api/devbox/credentials/revalidate", status_code=200,
             operation_id="devbox_credentials_revalidate",
             summary="Re-queue DevBox credential validation via a Worker job",
             description="Re-runs the deferred credential validation for the current "
             "user's DevBox credential. Personal/repo credentials are probed first: "
             "valid credentials are kept (409 already_valid), pending ones stay "
             "queued, and invalid/missing ones are re-minted via AK/SK only after "
             "the old relay key is reclaimed (409 reissue_requires_revoke when it "
             "cannot be reclaimed; 400 aksk_missing when no AK/SK is configured). "
             "Optionally, admins may pass provider_id (global path): it only probes "
             "the Provider's already-bound API key and never exchanges credentials. "
             "The control plane never calls the sandbox API: the job stays queued "
             "until a bound Worker claims it. 409 when already valid or validating, "
             "or when the provider's credential reference is broken "
             "(credential_missing / api_key_missing).")
def devbox_revalidate_cred(body: DevBoxRevalidateBody | None = None,
                           user: dict = Depends(require_org_member_or_admin)):
    _body = body or DevBoxRevalidateBody()
    pid = str(_body.provider_id or "").strip()
    if pid:
        return _revalidate_provider(pid, int(_body.credential_id or 0), user)
    return _revalidate_current_user(user)






def devbox_auto_provision_enabled() -> bool:
    try:
        _relay_base()
        return True
    except HTTPException:
        return False


def _owner_aks_for_cleanup(credential_id, owner_name: str = ""):
    if not (owner_name or "").strip():
        from src.domains.runtime.public import runtime_credential_owner_name
        owner_name = runtime_credential_owner_name(credential_id)
    from src.domains.mgmt.public import account_id_by_username_first_any
    owner_id = account_id_by_username_first_any(owner_name) or ""
    if not owner_id:
        raise RuntimeError("owner account id unresolved")
    from src.domains.mgmt.user import db as user_db
    cred = user_db.get_credential(owner_id, "huawei_cloud") or {}
    return (cred.get("ak") or "").strip(), (cred.get("sk") or "").strip()



class CredentialService:

    def mint(self, user: dict, spec: dict,
             ak: str = "", sk: str = "") -> dict:
        spec = dict(spec or {})
        if not ak or not sk:
            ak, sk = _get_ak_sk(user)
        key_name = (f"grape-devbox-{time.strftime('%Y%m%d%H%M%S')}"
                    f"-{secrets.token_hex(3)}")
        result = _relay_request(
            "POST", "/open-api-public/v1/relay/api-key", ak, sk,
            body={"name": key_name, "scope": "devbox"})
        api_key = (result.get("api_key") or "").strip()
        key_id = (result.get("id") or "").strip()
        if not api_key or not key_id:
            raise HTTPException(status_code=502, detail={
                "code": 502, "message": "平台响应异常（缺少 API Key），请稍后重试；持续失败请联系管理员"})

        from .settings import create_runtime_credential, RuntimeCredBody
        extra = {"relay_key_id": key_id, "relay_key_name": key_name}
        try:
            _ms = int(spec.get("max_sandboxes", 10))
        except (TypeError, ValueError):
            _ms = 10
        if _ms < 1 or (_DEVBOX_MAX_SANDBOXES_CAP and _ms > _DEVBOX_MAX_SANDBOXES_CAP):
            _ms = 10
        try:
            cred = create_runtime_credential(
                RuntimeCredBody(
                    name=(spec.get("name") or "").strip() or key_name,
                    scope=spec.get("scope") or "user",
                    repo_key=spec.get("repo_key") or "",
                    cred_type="sandbox", platform=DEVBOX_PLATFORM,
                    platform_endpoint=_devbox_api_url(),
                    platform_api_key=api_key,
                    max_sandboxes=_ms,
                    platform_extra_config=extra),
                user=user)
        except HTTPException:
            if not _relay_delete_key(ak, sk, key_id):
                log.warning(f"devbox: orphaned_relay_key name={key_name} id={key_id}")
            raise
        cid = int(cred.get("id") or 0)
        pid = str(cred.get("provider_id") or "")
        validation_info = _queue_credential_validation(
            provider_id=pid, credential_id=cid,
            created_by=str(user.get("username") or ""))
        return {"credential_id": cid,
                "provider_id": pid,
                "token": cred.get("token") or "",
                "name": cred.get("name") or "",
                "scope": cred.get("scope") or spec.get("scope") or "user",
                "relay_key_name": key_name,
                "validation": validation_info}

    def exchange(self, user: dict, spec: dict, ref) -> "_cred_src.CredentialRef":
        if str(getattr(ref, "scope", "") or "") == "global":
            return _cred_src.CredentialRef(
                provider_id=getattr(ref, "provider_id", ""), scope="global",
                source=_cred_src.SOURCE_MISSING, reason=_cred_src.REASON_API_KEY_MISSING)
        if int(getattr(ref, "credential_id", 0) or 0) > 0:
            return _reissue_devbox_credential(user, dict(spec or {}), ref)
        try:
            _relay_base()
        except HTTPException:
            return _cred_src.CredentialRef(
                provider_id=getattr(ref, "provider_id", ""),
                source=_cred_src.SOURCE_MISSING, reason=REASON_RELAY_UNAVAILABLE)
        ak, sk = _ak_sk_or_empty(user)
        if not ak or not sk:
            return _cred_src.CredentialRef(
                provider_id=getattr(ref, "provider_id", ""),
                source=_cred_src.SOURCE_MISSING, reason=REASON_AKSK_MISSING)
        owner = str(user.get("username") or "")
        with _mint_guard(owner):
            _cid, _relay_name = _recent_auto_credential(owner)
            if _cid:
                _pid, _ = _provider_row_for_credential(int(_cid))
                return _cred_src.CredentialRef(
                    source=_cred_src.SOURCE_EXISTING_KEY,
                    credential_id=int(_cid),
                    provider_id=str(_pid or ""),
                    provider_platform=DEVBOX_PLATFORM,
                    scope=str(spec.get("scope") or getattr(ref, "scope", "") or "user"),
                    api_key_available=True)
            ex = _exchange_devbox_credential(user, spec, ak=ak, sk=sk)
        return _cred_src.CredentialRef(
            source=_cred_src.SOURCE_AK_SK_EXCHANGE,
            credential_id=int(ex.get("credential_id") or 0),
            provider_id=str(ex.get("provider_id") or ""),
            provider_platform=DEVBOX_PLATFORM,
            scope=str(ex.get("scope") or "user"),
            api_key_available=True,
            exchange=ex)

    def resolve(self, *, provider_id=None, credential_id=0,
                repo_key: str = "", user=None,
                allow_exchange: bool = False,
                exchange_spec: dict | None = None):
        pid = str(provider_id or "").strip()
        if pid:
            prow = _cred_src.provider_row(pid)
            if not prow:
                return _cred_src.CredentialRef(
                    provider_id=pid, source=_cred_src.SOURCE_MISSING,
                    reason=REASON_PROVIDER_NOT_FOUND)
            if str(prow.get("platform") or "") != DEVBOX_PLATFORM:
                return _cred_src.CredentialRef(
                    provider_id=pid, provider_platform=str(prow.get("platform") or ""),
                    source=_cred_src.SOURCE_MISSING, reason=REASON_PLATFORM_UNSUPPORTED)
        ref = _cred_src.resolve_credential_source(
            provider_id=pid, credential_id=credential_id, repo_key=repo_key,
            user=user, allow_exchange=allow_exchange,
            exchange_spec=exchange_spec, exchange_fn=_devbox_exchange,
            platform=DEVBOX_PLATFORM)
        if (allow_exchange and ref.source == SOURCE_EXISTING_KEY
                and int(ref.credential_id or 0) > 0
                and str(ref.scope or "") != "global"
                and _validation_status_for_credential(ref.credential_id) == "invalid"):
            return _devbox_exchange(user or {}, dict(exchange_spec or {}), ref)
        return ref

    def revalidate_provider(self, provider_id: str, credential_id: int, user: dict) -> dict:
        if str(user.get("token_type") or "") != TOKEN_TYPE_ADMIN:
            raise HTTPException(status_code=403, detail={
                "code": 403, "message": "仅管理员可对指定 Provider 发起重新校验"})
        ref = resolve_devbox_credential_source(
            provider_id=provider_id, credential_id=credential_id,
            user=user, allow_exchange=False)
        if ref.source == SOURCE_MISSING:
            if ref.reason in (REASON_CREDENTIAL_MISSING, REASON_API_KEY_MISSING):
                from src.domains.mgmt.provider_validation import (
                    mark_credential_ref_invalid,
                )
                try:
                    mark_credential_ref_invalid(
                        provider_id, _ADMIN_MESSAGES.get(ref.reason, _MISSING_MESSAGES.get(ref.reason, "")),
                        source="revalidate")
                except Exception as e:
                    log.warning(f"devbox: credential-ref invalid write failed "
                                f"provider={provider_id}: {e}")
            _status, _detail = _missing_payload(ref)
            if ref.reason in (REASON_CREDENTIAL_MISSING, REASON_API_KEY_MISSING):
                _detail = dict(_detail)
                _detail["message"] = _ADMIN_MESSAGES.get(ref.reason, _detail.get("message", ""))
            raise HTTPException(status_code=_status, detail=_detail)

        from src.domains.mgmt.provider_validation import provider_state
        state = provider_state(provider_id) or {}
        if str(state.get("validation_status") or "") == "valid":
            raise HTTPException(status_code=409, detail={
                "code": 409, "message": "凭据已校验通过，无需重复校验", "reason": "already_valid"})
        if state.get("validation_job_active") or \
                str(state.get("validation_status") or "") == "validating":
            raise HTTPException(status_code=409, detail={
                "code": 409, "message": "校验任务进行中，请稍候", "reason": "validation_in_progress"})
        info = _queue_credential_validation(
            provider_id, int(ref.credential_id or 0),
            created_by=str(user.get("username") or "admin"))
        if not info.get("queued"):
            raise HTTPException(status_code=503, detail={
                "code": 503, "message": "校验任务入队失败，请稍后重试"})
        return {"provider_id": str(provider_id),
                "credential_id": int(ref.credential_id or 0),
                "validation_status": info.get("status") or "pending",
                "validation_job_id": info.get("job_id") or "",
                "source": ref.source, "scope": ref.scope,
                "api_key_available": bool(ref.api_key_available),
                "admin_action_required": str(state.get("validation_status") or "") == "invalid",
                "validation": info}

    def revoke(self, credential_id, owner_name: str = "") -> dict | None:
        from src.domains.mgmt.provider_credential_ref import (
            provider_binding_for_credential,
        )
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            pid, _role = provider_binding_for_credential(c, credential_id)
            if not pid:
                return None
            if str(_role or "") not in ("primary", "legacy"):
                return None
            c.execute(
                "SELECT extra_config FROM grape_t_sandbox_provider_config "
                "WHERE id=?", (pid,))
            row = c.fetchone()
        if not row:
            return None
        try:
            extra = json.loads(row[0]) if row[0] else {}
        except Exception as _e:
            log.debug(f"devbox credential extra_config unparsable: {_e}")
            return None
        key_id = (extra.get("relay_key_id") or "").strip()
        if not key_id:
            return None
        name = extra.get("relay_key_name") or key_id
        try:
            ak, sk = _owner_aks_for_cleanup(credential_id, owner_name)
        except Exception as e:
            log.warning(f"devbox: relay cleanup AK/SK lookup failed (cred={credential_id}): {e}")
            ak = sk = ""
        ok = bool(ak and sk and _relay_delete_key(ak, sk, key_id))
        if ok:
            _mark_relay_key_reclaimed(provider_id=pid, credential_id=credential_id, key_id=key_id)
        else:
            log.warning(f"devbox: orphaned_relay_key name={name} id={key_id}")
        return {
            "status": "ok" if ok else "failed",
            "key_name": name,
            "cleanup_url": _relay_base() + _KEYS_PAGE_PATH,
        }


    def queue_validation(self, provider_id: str, credential_id: int,
                         created_by: str = "") -> dict:
        return _queue_credential_validation(
            provider_id=provider_id, credential_id=credential_id,
            created_by=created_by)

    def invalid_cleanup(self, credential_id: int, *, reclaim: bool):
        if int(credential_id or 0) <= 0:
            return None
        if not reclaim:
            extra = _credential_provider_extra(credential_id)
            if not str(extra.get("relay_key_id") or "").strip():
                return None
            return {"status": "retained",
                    "key_name": str(extra.get("relay_key_name") or "")}
        return self.revoke(credential_id)


class ReissuePolicy:

    def reissue(self, user: dict, spec: dict,
                ref) -> "_cred_src.CredentialRef":
        old_cid = int(getattr(ref, "credential_id", 0) or 0)
        owner = str(user.get("username") or "")
        scope = str(spec.get("scope") or getattr(ref, "scope", "") or "user")
        if old_cid <= 0:
            return _cred_src.CredentialRef(
                provider_id=getattr(ref, "provider_id", ""),
                source=_cred_src.SOURCE_MISSING, reason=REASON_CREDENTIAL_MISSING)
        if _credential_binding_role(old_cid) not in ("", "primary", "legacy"):
            raise HTTPException(status_code=409, detail={
                "code": 409, "reason": REASON_REISSUE_REQUIRES_REVOKE,
                "message": _MISSING_MESSAGES[REASON_REISSUE_REQUIRES_REVOKE]})
        with _reissue_guard(owner, scope) as guard:
            try:
                try:
                    _relay_base()
                except HTTPException:
                    guard.ok = False
                    return _cred_src.CredentialRef(
                        provider_id=getattr(ref, "provider_id", ""),
                        source=_cred_src.SOURCE_MISSING, reason=REASON_RELAY_UNAVAILABLE)
                ak, sk = _ak_sk_or_empty(user)
                if not ak or not sk:
                    guard.ok = False
                    return _cred_src.CredentialRef(
                        provider_id=getattr(ref, "provider_id", ""),
                        source=_cred_src.SOURCE_MISSING, reason=REASON_AKSK_MISSING)
                with _mint_guard(owner):
                    _pid_now, _ = _provider_row_for_credential(old_cid)
                    if not _pid_now:
                        _winner_cid, _ = _recent_auto_credential(owner)
                        if _winner_cid and int(_winner_cid) != old_cid:
                            _wp, _ = _provider_row_for_credential(int(_winner_cid))
                            return _cred_src.CredentialRef(
                                source=_cred_src.SOURCE_EXISTING_KEY,
                                credential_id=int(_winner_cid),
                                provider_id=str(_wp or ""),
                                provider_platform=DEVBOX_PLATFORM,
                                scope=scope, api_key_available=True)
                    old_pid = str(_pid_now or getattr(ref, "provider_id", "") or "")
                    extra = _credential_provider_extra(old_cid)
                    key_id = str(extra.get("relay_key_id") or "").strip()
                    _reclaimed = bool(extra.get("relay_key_reclaimed_at"))
                    if key_id:
                        if not _relay_delete_key(ak, sk, key_id):
                            raise HTTPException(status_code=409, detail={
                                "code": 409, "reason": REASON_REISSUE_REQUIRES_REVOKE,
                                "message": _MISSING_MESSAGES[REASON_REISSUE_REQUIRES_REVOKE]})
                        _mark_relay_key_reclaimed(provider_id=old_pid,
                                                  credential_id=old_cid, key_id=key_id)
                    elif not _reclaimed:
                        raise HTTPException(status_code=409, detail={
                            "code": 409, "reason": REASON_REISSUE_REQUIRES_REVOKE,
                            "message": _MISSING_MESSAGES[REASON_REISSUE_REQUIRES_REVOKE]})
                    try:
                        ex = _exchange_devbox_credential(user, spec, ak=ak, sk=sk)
                    except HTTPException as e:
                        _err = f"reissue failed: {getattr(e, 'detail', e)}"[:512]
                        try:
                            from src.domains.mgmt.provider_validation import mark_credential_ref_invalid
                            mark_credential_ref_invalid(old_pid, _err, source="reissue")
                        except Exception as _me:
                            log.warning(f"devbox: mark old credential invalid failed cid={old_cid}: {_me}")
                        try:
                            from src.kernel.session_manager import db as _db, db_lock as _lock
                            with _lock:
                                _c = _db.cursor()
                                _c.execute(
                                    "UPDATE grape_t_sandbox_provider_config SET validation_error=? "
                                    "WHERE id=? AND COALESCE(validation_status,'')='invalid'",
                                    (_err, str(old_pid or "")))
                                _db.commit()
                        except Exception as _we:
                            log.warning(f"devbox: write reissue failure reason failed cid={old_cid}: {_we}")
                        try:
                            from src.domains.mgmt.auth.audit import log_audit
                            log_audit("devbox_credential_reissue_failed",
                                      detail={"credential_id": str(old_cid), "provider_id": old_pid,
                                              "owner": owner,
                                              "reason": str(getattr(e, "detail", e))[:256]})
                        except Exception as _ae:
                            log.warning(f"devbox: reissue-failed audit failed cid={old_cid}: {_ae}")
                        log.warning(f"devbox: reissue failed after revoke, old credential kept "
                                    f"(invalid, reclaim stamp kept) cred={old_cid} owner={owner}: {e}")
                        raise
                    _purge_replaced_credential(old_cid)
                    try:
                        from src.domains.mgmt.auth.audit import log_audit
                        log_audit("devbox_credential_reissued",
                                  detail={"old_credential_id": str(old_cid),
                                          "new_credential_id": str(int(ex.get("credential_id") or 0)),
                                          "owner": owner, "scope": scope,
                                          "old_relay_key_id": key_id})
                    except Exception as _ae:
                        log.warning(f"devbox: reissue-success audit failed cid={old_cid}: {_ae}")
                    guard.ok = True
                    return _cred_src.CredentialRef(
                        source=_cred_src.SOURCE_AK_SK_EXCHANGE,
                        credential_id=int(ex.get("credential_id") or 0),
                        provider_id=str(ex.get("provider_id") or ""),
                        provider_platform=DEVBOX_PLATFORM,
                        scope=str(ex.get("scope") or scope),
                        api_key_available=True,
                        exchange=ex)
            except BaseException:
                guard.ok = False
                raise

    def revalidate_current_user(self, user: dict) -> dict:
        _relay_base()
        owner = user.get("username") or ""
        cid, _relay_key_name = _existing_auto_credential_info(owner)
        if cid:
            pid, _row = _provider_row_for_credential(cid)
            if not pid:
                raise HTTPException(status_code=409, detail={
                    "code": 409, "message": "凭据没有关联的 Provider，请吊销后重新生成"})
            _val = _provider_validation_for_credential(cid)
            _st = str(_val.get("validation_status") or "")
            if _st == "valid":
                raise HTTPException(status_code=409, detail={
                    "code": 409, "reason": "already_valid",
                    "message": "凭据已校验通过，无需重复校验"})
            if _val.get("validation_job_active") or _st == "validating":
                raise HTTPException(status_code=409, detail={
                    "code": 409, "reason": "validation_in_progress",
                    "message": "校验任务进行中，请稍候"})
            _scope = str((_cred_src.credential_row(cid) or {}).get("scope") or "user")
            ref = resolve_devbox_credential_source(
                credential_id=int(cid), user=user, allow_exchange=(_st == "invalid"),
                exchange_spec={"scope": _scope, "name": "", "max_sandboxes": 10})
            if ref.source == SOURCE_MISSING:
                _status, _detail = _missing_payload(ref)
                raise HTTPException(status_code=_status, detail=_detail)
            info = _queue_credential_validation(
                str(ref.provider_id or pid), int(ref.credential_id or cid), created_by=owner)
            if not info.get("queued"):
                raise HTTPException(status_code=503, detail={
                    "code": 503, "message": "校验任务入队失败，请稍后重试"})
            return {"id": int(ref.credential_id or cid), "provider_id": str(ref.provider_id or pid),
                    "validation_status": info.get("status") or "pending",
                    "validation_job_id": info.get("job_id") or "",
                    "source": ref.source, "validation": info,
                    "reissued": ref.source == SOURCE_AK_SK_EXCHANGE}

        ref = resolve_devbox_credential_source(
            user=user, allow_exchange=True,
            exchange_spec={"scope": "user", "name": "", "max_sandboxes": 10})
        if ref.source == SOURCE_MISSING:
            _status, _detail = _missing_payload(ref)
            raise HTTPException(status_code=_status, detail=_detail)
        info = _queue_credential_validation(
            str(ref.provider_id or ""), int(ref.credential_id or 0), created_by=owner)
        if not info.get("queued"):
            raise HTTPException(status_code=503, detail={
                "code": 503, "message": "校验任务入队失败，请稍后重试"})
        return {"id": int(ref.credential_id or 0), "provider_id": str(ref.provider_id or ""),
                "validation_status": info.get("status") or "pending",
                "validation_job_id": info.get("job_id") or "",
                "source": ref.source, "validation": info,
                "reissued": False}


    @contextmanager
    def guard(self, owner: str, scope: str):
        with _reissue_guard(owner, scope) as state:
            yield state

class QuotaGuard:

    def has_existing(self, owner: str) -> bool:
        return bool(_existing_auto_credential(owner))

    def existing_info(self, owner: str) -> tuple:
        return _existing_auto_credential_info(owner)

    def ensure_create_allowed(self, owner: str) -> tuple:
        if not self.has_existing(owner):
            return None, ""
        existing_cid, existing_key = self.existing_info(owner)
        if existing_cid and _validation_status_for_credential(existing_cid) == "valid":
            raise HTTPException(status_code=409, detail={
                "code": 409, "reason": "already_valid",
                "message": "已存在一枚已校验通过的 DevBox 沙箱凭据（每用户限一枚），"
                           "如需重新生成请先吊销现有凭据"})
        if not existing_cid:
            raise HTTPException(status_code=409, detail={
                "code": 409, "reason": "credential_already_exists",
                "message": "已存在一枚 DevBox 沙箱凭据（每用户限一枚），如需重新生成请先吊销现有凭据"})
        return existing_cid, existing_key

    def lock(self, owner: str):
        return _mint_guard(owner)

    def recent(self, owner: str) -> tuple:
        return _recent_auto_credential(owner)


_credential_service = CredentialService()
_reissue_policy = ReissuePolicy()
_quota_guard = QuotaGuard()

def resolve_devbox_credential_source(*, provider_id=None, credential_id=0,
                                     repo_key: str = "", user=None,
                                     allow_exchange: bool = False,
                                     exchange_spec: dict | None = None):
    return _credential_service.resolve(
        provider_id=provider_id, credential_id=credential_id, repo_key=repo_key,
        user=user, allow_exchange=allow_exchange, exchange_spec=exchange_spec)


def _exchange_devbox_credential(user: dict, spec: dict,
                                ak: str = "", sk: str = "") -> dict:
    return _credential_service.mint(user, spec, ak=ak, sk=sk)


def _devbox_exchange(user: dict, spec: dict, ref) -> "_cred_src.CredentialRef":
    return _credential_service.exchange(user, spec, ref)


def _revalidate_provider(provider_id: str, credential_id: int, user: dict) -> dict:
    return _credential_service.revalidate_provider(provider_id, credential_id, user)


def revoke_relay_key_for_credential(credential_id, owner_name: str = "") -> dict | None:
    return _credential_service.revoke(credential_id, owner_name)


def _reissue_devbox_credential(user: dict, spec: dict,
                               ref) -> "_cred_src.CredentialRef":
    return _reissue_policy.reissue(user, spec, ref)


def _revalidate_current_user(user: dict) -> dict:
    return _reissue_policy.revalidate_current_user(user)


from src.domains.mgmt import provider_validation as _provider_validation

_provider_validation.register_cleanup_handler(
    DEVBOX_PLATFORM, _credential_service.invalid_cleanup)
