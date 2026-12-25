from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from src.api.deps import require_admin
from src.kernel.config import log
from src.kernel.env_values import env_int

router = APIRouter(prefix="/system-llm-credentials", tags=["admin-system-llm"])

_SYSTEM_LLM_CONNECT_TIMEOUT_DEFAULT = 8


def system_llm_connect_timeout_sec() -> int:
    return env_int("SYSTEM_LLM_CONNECT_TIMEOUT_SEC",
                   _SYSTEM_LLM_CONNECT_TIMEOUT_DEFAULT, minimum=1)


SYSTEM_LLM_CONNECT_TIMEOUT_SEC = system_llm_connect_timeout_sec()


class SystemLLMBody(BaseModel):
    engine_type: str = "common"
    provider: str = "custom"
    api_key: str = ""
    base_url: str = ""
    model: str = ""
    enabled: bool = True


class ToggleBody(BaseModel):
    enabled: bool = True


@router.get("", operation_id="admin_system_llm_list",
            summary="List system LLM credentials (admin console only)")
def list_system_llm(admin: dict = Depends(require_admin)):
    from src.domains.mgmt.public import list_system_llm_credentials
    return {"credentials": list_system_llm_credentials()}


@router.post("", operation_id="admin_system_llm_upsert",
             summary="Create or update a system LLM credential")
def upsert_system_llm(body: SystemLLMBody, admin: dict = Depends(require_admin)):
    from src.kernel.crypto import encrypt
    from src.kernel.session_manager import db, db_lock
    from src.kernel.sandbox_uid import new_row_uid
    from src.domains.contracts.sandbox_jobs_contract import has_engine_type
    from datetime import datetime, timezone

    engine_type = (body.engine_type or "common").strip()
    if engine_type != "common" and not has_engine_type(engine_type):
        raise HTTPException(400, detail={"code": 400, "error_code": "INVALID_ENGINE",
                                         "message": f"invalid engine_type: {engine_type}"})
    provider = (body.provider or "custom").strip()
    valid = {"openai", "azure", "deepseek", "zhipu", "moonshot", "qwen", "custom"}
    if provider not in valid:
        raise HTTPException(400, detail={"code": 400, "error_code": "INVALID_PROVIDER",
                                         "message": f"unsupported provider: {provider}"})
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT id, api_key_enc FROM grape_t_system_llm_credentials WHERE engine_type=?",
                        (engine_type,)).fetchone()
        if body.api_key.strip():
            enc = encrypt(body.api_key.strip())
        elif row and row[1]:
            enc = row[1]
        else:
            raise HTTPException(400, detail={"code": 400, "error_code": "API_KEY_REQUIRED",
                                             "message": "首次配置必须提供 API key"})
        action = "update" if row else "create"
        _audit_event = ("admin_system_llm_updated" if row
                        else "admin_system_llm_created")
        if row:
            c.execute("UPDATE grape_t_system_llm_credentials SET provider=?, api_key_enc=?, "
                      "base_url=?, model=?, enabled=?, updated_by=?, updated_at=? WHERE id=?",
                      (provider, enc, body.base_url, body.model, 1 if body.enabled else 0,
                       admin.get("username") or "", now, row[0]))
            rid = row[0]
        else:
            rid = new_row_uid()
            c.execute("INSERT INTO grape_t_system_llm_credentials (id, engine_type, provider, api_key_enc, "
                      "base_url, model, enabled, created_by, updated_by, created_at, updated_at) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (rid, engine_type, provider, enc, body.base_url, body.model,
                       1 if body.enabled else 0, admin.get("username") or "",
                       admin.get("username") or "", now, now))
        db.commit()
    log.info(f"system LLM credential saved: id={rid} engine={engine_type} provider={provider} "
             f"by={admin.get('username') or ''}")
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit(_audit_event, operator_id=admin.get("id") or 0,
                  user_id=str(admin.get("id") or ""),
                  detail={"id": str(rid), "engine": engine_type, "source": "system",
                          "action": action})
    except Exception as _audit_e:
        log.warning(f"system llm credential save audit failed: {_audit_e}")
    return {"id": rid, "message": "系统 LLM 凭据已保存"}


@router.put("/{cred_id}/toggle", operation_id="admin_system_llm_toggle",
            summary="Enable or disable a system LLM credential")
def toggle_system_llm(cred_id: str, body: ToggleBody, admin: dict = Depends(require_admin)):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT id, engine_type FROM grape_t_system_llm_credentials WHERE id=?",
                        (cred_id,)).fetchone()
        if not row:
            raise HTTPException(404, detail={"code": 404, "message": "凭据不存在"})
        c.execute("UPDATE grape_t_system_llm_credentials SET enabled=?, updated_by=? WHERE id=?",
                  (1 if body.enabled else 0, admin.get("username") or "", cred_id))
        db.commit()
    try:
        from src.domains.mgmt.auth.audit import log_audit
        _event_type = ("admin_system_llm_enabled" if body.enabled
                       else "admin_system_llm_disabled")
        log_audit(_event_type, operator_id=admin.get("id"),
                  user_id=str(admin.get("id") or ""),
                  detail={"id": str(cred_id), "engine": str(row[1] or ""), "source": "system",
                          "action": "enable" if body.enabled else "disable"})
    except Exception as _audit_e:
        log.warning(f"system llm credential toggle audit failed: {_audit_e}")
    return {"message": "已更新"}


@router.delete("/{cred_id}", operation_id="admin_system_llm_delete",
               summary="Delete a system LLM credential")
def delete_system_llm(cred_id: str, admin: dict = Depends(require_admin)):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT id, engine_type FROM grape_t_system_llm_credentials WHERE id=?",
                        (cred_id,)).fetchone()
        if not row:
            raise HTTPException(404, detail={"code": 404, "message": "凭据不存在"})
        c.execute("DELETE FROM grape_t_system_llm_credentials WHERE id=?", (cred_id,))
        db.commit()
    log.info(f"system LLM credential deleted: id={cred_id} by={admin.get('username') or ''}")
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("admin_system_llm_deleted", operator_id=admin.get("id"),
                  user_id=str(admin.get("id") or ""),
                  detail={"id": str(cred_id), "engine": str(row[1] or ""), "source": "system",
                          "action": "delete"})
    except Exception as _audit_e:
        log.warning(f"system llm credential delete audit failed: {_audit_e}")
    return {"message": "已删除"}


@router.post("/{cred_id}/health-check", operation_id="admin_system_llm_health",
             summary="Probe a system LLM credential with a tiny chat request")
def health_check_system_llm(cred_id: str, admin: dict = Depends(require_admin)):
    import json
    import time
    import urllib.request
    from urllib.parse import urlsplit

    from src.domains.mgmt import llm_endpoint_guard as _guard
    from src.kernel.crypto import decrypt
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT provider, api_key_enc, base_url, model FROM grape_t_system_llm_credentials "
                        "WHERE id=?", (cred_id,)).fetchone()
    if not row:
        raise HTTPException(404, detail={"code": 404, "message": "凭据不存在"})
    provider, key_enc, base_url, model = row
    key = decrypt(key_enc) if key_enc else ""
    if not key or not base_url or not model:
        _missing = "/".join(n for n, v in (("api_key", key), ("base_url", base_url),
                                           ("model", model)) if not v)
        log.warning(f"[system-llm] health-check skipped cred={cred_id} provider={provider} "
                    f"host=- status_code=0 latency_ms=- ok=false "
                    f"error=incomplete_credentials missing={_missing}")
        return {"ok": False, "message": "provider/base_url/model/api_key 不完整"}
    try:
        _guard.validate_llm_base_url(base_url)
    except _guard.EndpointGuardError as e:
        log.warning(f"[system-llm] health-check blocked cred={cred_id} provider={provider} "
                    f"host=- status_code=0 latency_ms=- ok=false "
                    f"error=endpoint_rejected code={e.code} reason={e.message}")
        return {"ok": False, "status_code": 0, "error_code": e.code,
                "message": f"连接被拒绝：{e.message}"}
    url = _guard.chat_completions_url(base_url)
    host = (urlsplit(url).netloc or str(base_url or ""))[:200].replace("\r", " ").replace("\n", " ")
    payload = json.dumps({"model": model, "messages": [{"role": "user", "content": "ping"}],
                          "max_tokens": 1}).encode()
    headers = {"Content-Type": "application/json"}
    if str(provider).lower() == "azure":
        headers["api-key"] = key
    else:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    _t0 = time.perf_counter()
    try:
        with _guard.safe_llm_request(req, timeout=system_llm_connect_timeout_sec()) as resp:
            status_code = getattr(resp, "status", 0) or 0
            latency_ms = round((time.perf_counter() - _t0) * 1000)
            ok = 200 <= status_code < 300
            if ok:
                log.info(f"[system-llm] health-check ok cred={cred_id} provider={provider} "
                         f"host={host} status_code={status_code} latency_ms={latency_ms} ok=true")
            else:
                log.warning(f"[system-llm] health-check failed cred={cred_id} provider={provider} "
                            f"host={host} status_code={status_code} latency_ms={latency_ms} "
                            f"ok=false error=http_status")
            return {"ok": ok, "status_code": status_code,
                    "message": "连接成功" if status_code < 300 else "平台返回异常"}
    except _guard.EndpointGuardError as e:
        latency_ms = round((time.perf_counter() - _t0) * 1000)
        log.warning(f"[system-llm] health-check failed cred={cred_id} provider={provider} "
                    f"host={host} status_code=0 latency_ms={latency_ms} "
                    f"ok=false error=endpoint_rejected code={e.code} reason={e.message}")
        return {"ok": False, "status_code": 0, "error_code": e.code,
                "message": f"连接失败：{e.message}"}
    except Exception as e:
        latency_ms = round((time.perf_counter() - _t0) * 1000)
        log.warning(f"[system-llm] health-check failed cred={cred_id} provider={provider} "
                    f"host={host} status_code=0 latency_ms={latency_ms} "
                    f"ok=false error={type(e).__name__}")
        return {"ok": False, "status_code": 0, "message": f"连接失败：{type(e).__name__}"}
