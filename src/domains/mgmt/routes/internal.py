from __future__ import annotations
from src.kernel.audit.decorators import audited

from fastapi import APIRouter, HTTPException, Request

from src.domains.mgmt import public as _mgmt_public
from src.kernel.audit.config import QUERY_DEFAULT_LIMIT
from src.kernel.gsb.provider import get_local_service as _get_local


def _mgmt_local():
    return _get_local("mgmt")

router = APIRouter(prefix="/internal", tags=["internal-mgmt"], include_in_schema=False)
readonly_router = APIRouter(prefix="/internal", tags=["internal-mgmt-readonly"],
                            include_in_schema=False)


@readonly_router.get("/admin/audit-logs/platform", operation_id="mgmt_admin_audit_platform")
async def admin_audit_platform(
    size: int = QUERY_DEFAULT_LIMIT, afterId: int | None = None,
    domain: str = "", eventType: str = "", actor: str = "", actorScope: str = "",
    result: str = "", opType: str = "", targetType: str = "", targetId: str = "",
    traceId: str = "", keyword: str = "", since: str = "", until: str = "",
):
    from src.domains.mgmt.audit.admin_query import query as _admin_query
    from src.domains.mgmt.auth import audit as _audit

    try:
        with _audit.db_lock:
            return _admin_query(
                _audit.db, size=size, after_id=afterId,
                domain=domain, event_type=eventType, actor=actor,
                actor_scope=actorScope, result=result, op_type=opType,
                target_type=targetType, target_id=targetId, trace_id=traceId,
                keyword=keyword, since=since, until=until,
            )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "INVALID_AUDIT_QUERY", "message": str(exc)})


@readonly_router.get("/admin/audit-logs/platform/{log_id}",
                     operation_id="mgmt_admin_audit_platform_detail")
async def admin_audit_platform_detail(log_id: int):
    from src.domains.mgmt.audit.admin_query import get as _admin_get
    from src.domains.mgmt.auth import audit as _audit

    with _audit.db_lock:
        item = _admin_get(_audit.db, log_id)
    if item is None:
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "AUDIT_LOG_NOT_FOUND", "message": "audit log not found"})
    return item
xwrite_router = APIRouter(prefix="/internal", tags=["internal-mgmt-xwrite"],
                          include_in_schema=False)



@readonly_router.post("/authz/check", operation_id="mgmt_authz_check")
async def authz_check(body: dict) -> dict:
    return _get_local("mgmt").authz_check(body or {})


@readonly_router.get("/repos/{repo_key:path}/webhook-config",
                     operation_id="mgmt_repo_webhook_config")
async def get_repo_webhook_config(repo_key: str) -> dict:
    return _get_local("mgmt").get_repo_webhook_config(repo_key)


@readonly_router.get("/repos/{repo_key:path}/bot-config",
                     operation_id="mgmt_repo_bot_config")
async def get_bot_config(repo_key: str) -> dict:
    return _get_local("mgmt").get_bot_config(repo_key)


@readonly_router.get("/sessions/{repo_key:path}/{agent_type}",
                     operation_id="mgmt_agent_session_get")
async def get_agent_session(repo_key: str, agent_type: str) -> dict:
    return _get_local("mgmt").get_agent_session(repo_key, agent_type)


@readonly_router.get("/scenes/{repo_key:path}", operation_id="mgmt_scenes_list")
async def get_scenes(repo_key: str) -> list:
    return _get_local("mgmt").get_scene_config(repo_key)


@readonly_router.get("/scenes/{scene_id}/engine-ids", operation_id="mgmt_scene_engine_ids")
async def get_scene_engine_ids(scene_id: str) -> list:
    return _get_local("mgmt").get_scene_pool_engine_ids(scene_id)


@readonly_router.post("/tokens/verify", operation_id="mgmt_token_verify")
@audited
async def verify_token(body: dict) -> dict:
    return _get_local("mgmt").verify_session_token((body or {}).get("token_hash", ""))


@readonly_router.get("/platform-cards", operation_id="mgmt_platform_cards")
async def get_platform_cards(enabled_only: bool = True) -> list:
    return _get_local("mgmt").get_repo_platform_cards(bool(enabled_only))


@readonly_router.get("/skills/{skill_id}", operation_id="mgmt_skill_get")
async def get_skill(skill_id: str) -> dict:
    result = _get_local("mgmt").get_skill(skill_id)
    return result if isinstance(result, dict) else {"result": result}


@readonly_router.get("/accounts/{account_id}", operation_id="mgmt_accounts_get")
async def get_account(account_id: str) -> dict:
    return _mgmt_local().get_account(account_id) or {}


@readonly_router.get("/knowledge/{knowledge_id}", operation_id="mgmt_knowledge_get")
async def get_knowledge(knowledge_id: int) -> dict:
    return _mgmt_local().get_knowledge(knowledge_id) or {}


@readonly_router.post("/user-mapping", operation_id="mgmt_user_mapping_batch")
@audited
async def get_user_mapping_batch(body: dict) -> list:
    return _mgmt_local().get_user_mapping_batch(list((body or {}).get("keys") or []))


@readonly_router.get("/repos/{repo_key:path}", operation_id="mgmt_repo_bundle")
async def get_repo_bundle(repo_key: str) -> dict:
    return _mgmt_local().get_repo_bundle(repo_key)



def _xwrite_apply(action: str, payload: dict, idempotency_key: str) -> dict:
    from src.kernel import cross_write as xw

    handlers = {
        "feishu_onboard_task_delete": lambda p: {"deleted": _mgmt_public.delete_feishu_onboard_task(
            str(p["app_id"]))},
        "user_mapping_feishu_upsert": lambda p: _mgmt_public.upsert_user_mapping_feishu(
            str(p["user_id"]), str(p["open_id"]), str(p.get("feishu_name", "")),
            str(p.get("app_id", ""))),
        "user_mapping_feishu_clear": lambda p: {"cleared": _mgmt_public.clear_user_mapping_feishu(
            str(p.get("user_id", "")), str(p.get("app_id", "")))},
        "scene_nodes_set": lambda p: _mgmt_public.set_scene_nodes(
            str(p["nodes_json"]), scene_id=p.get("scene_id"), row_id=p.get("row_id"),
            repo_key=p.get("repo_key")),
        "user_feedback_add": lambda p: {"id": _mgmt_public.add_user_feedback(
            dict(p.get("fields") or {}), str(p.get("created_at", "")))},
        "inbound_message_save": lambda p: {"saved": _mgmt_public.save_inbound_message(
            str(p["installation_id"]), str(p["message_id"]), str(p.get("chat_id", "")),
            str(p.get("sender_id", "")), str(p.get("text", "")),
            str(p.get("created_at", "")))},
        "outbound_card_upsert": lambda p: {"rows": _mgmt_public.upsert_outbound_card(
            str(p["out_track_id"]), str(p.get("installation_id", "")),
            str(p.get("channel_type", "")), str(p.get("channel_chat_id", "")),
            str(p.get("chat_type", "")), str(p.get("payload", "")),
            str(p.get("status", "pending")), str(p.get("last_error", "")))},
        "scene_deploy_url_set": lambda p: {"updated": _mgmt_public.set_scene_deploy_url(
            str(p["deploy_url"]), scene_id=p.get("scene_id"), row_id=p.get("row_id"),
            repo_key=p.get("repo_key"))},
    }
    fn = handlers.get(action)
    if fn is None:
        raise ValueError(f"unregistered xwrite action: {action!r}")
    if not xw.claim_applied(idempotency_key, action):
        return {"status": "duplicate", "action": action, "idempotency_key": idempotency_key}
    return {"status": "applied", "action": action, "result": fn(payload or {})}


@xwrite_router.post("/xwrite/apply", operation_id="mgmt_xwrite_apply")
@audited
async def xwrite_apply_http(request: Request, body: dict) -> dict:
    result = await xwrite_apply(body)
    _audit_xwrite(request, str((body or {}).get("action") or ""),
                  str((body or {}).get("idempotency_key") or ""),
                  dict((body or {}).get("payload") or {}), result)
    return result


async def xwrite_apply(body: dict) -> dict:
    body = body or {}
    action = str(body.get("action") or "")
    key = str(body.get("idempotency_key") or "")
    if not action or not key:
        return {"status": "rejected", "error": "action and idempotency_key are required"}
    try:
        return _xwrite_apply(action, dict(body.get("payload") or {}), key)
    except ValueError as exc:
        return {"status": "rejected", "error": str(exc)}


def _xwrite_digest(value) -> str:
    import hashlib
    import json as _json
    try:
        raw = _json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        raw = str(value)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _audit_xwrite(request, action: str, key: str, payload: dict, result: dict) -> None:
    try:
        from src.domains.mgmt.auth.audit import log_audit
        from src.kernel.config import log as _log
        caller = ""
        try:
            caller = getattr(request.state, "service_caller", "") or ""
        except Exception:
            caller = ""
        _hdrs = getattr(request, "headers", None) or {}
        log_audit(
            event_type="cross_write_apply",
            ip=(request.client.host if getattr(request, "client", None) else "") or "",
            detail={
                "action": action,
                "idempotency_key": key,
                "caller_service": caller,
                "status": str(result.get("status") or ""),
                "payload_digest": _xwrite_digest(payload),
                "result_digest": _xwrite_digest(result.get("result")),
                "service_token_seen": bool(_hdrs.get("X-Service-Token")) if _hdrs else False,
            },
        )
    except Exception as exc:
        from src.kernel.config import log as _log2
        _log2.warning(f"xwrite audit failed (action={action}, key={key}): {exc}")
