from __future__ import annotations
from src.kernel.audit.decorators import audited

import json

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from src.api.deps import get_current_user_or_api_key, check_repo_access, check_repo_write_access
from src.kernel.config import log

_IM_AUDIT_MISSING_WARNED: set[str] = set()

router = APIRouter(prefix="/api/im", tags=["im"])


class InstallationStatusBody(BaseModel):
    status: str


def _audit_im(user: dict, request: Request | None, action: str, *,
              installation_id: str = "", channel_type: str = "", scope: str = "",
              extra: dict | None = None) -> None:
    try:
        from src.domains.mgmt.auth import audit as auth_audit
        ip = ""
        try:
            ip = (request.client.host if request and request.client else "") or ""
        except Exception:
            ip = ""
        detail = {"action": action, "installation_id": installation_id,
                  "channel_type": channel_type, "scope": scope}
        if extra:
            detail.update({k: v for k, v in extra.items() if v is not None})
        from src.kernel.user_ids import norm_uid
        auth_audit.log_audit("im_installation_change",
                             user_id=norm_uid(user.get("id") or 0),
                             operator_id=norm_uid(user.get("id") or 0),
                             ip=ip, detail=detail)
    except ImportError as _ie:
        if "src.auth" not in _IM_AUDIT_MISSING_WARNED:
            _IM_AUDIT_MISSING_WARNED.add("src.auth")
            log.debug(f"IM audit unavailable in this build ({_ie}); audit skipped")
    except Exception as e:
        log.warning(f"IM audit log failed (action={action}): {e}")


def _db_conn():
    from src.domains.runtime.public import im_db_connection
    return im_db_connection()


def _engine():
    from src.domains.runtime.public import resolve_engine
    return resolve_engine()


def _masked_config(raw: str) -> dict:
    try:
        cfg = json.loads(raw or "{}")
    except Exception:
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    out = {"app_id": str(cfg.get("app_id", ""))}
    out["app_secret"] = "********" if cfg.get("app_secret") else ""
    return out


def _connected_ids() -> set:
    eng = _engine()
    sup = getattr(eng, "supervisor", None) if eng else None
    try:
        return set(sup._channels) if sup else set()
    except Exception:
        return set()


def _instance_id() -> str:
    eng = _engine()
    return str(getattr(eng, "instance_id", "") or "") if eng else ""


def _lease_connected_owners() -> dict:
    try:
        from src.domains.mgmt.public import live_channel_lease_owners
        owners = live_channel_lease_owners()
    except Exception as e:
        log.warning(f"IM lease snapshot read failed: {e}")
        return {}
    return {str(i): str(o) for i, o in (owners or {}).items()}


@router.get("/status")
def im_engine_status(user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.runtime.public import engine_mode
    eng = _engine()
    mode = engine_mode()
    health = {}
    if eng is not None:
        try:
            health = eng.health()
        except Exception:
            health = {}
    conn = _db_conn()
    try:
        rows = conn.execute(
            "SELECT status, COUNT(*) FROM grape_t_channel_installation GROUP BY status"
        ).fetchall()
    finally:
        conn.close()
    counts = {str(r[0]): int(r[1]) for r in rows or []}
    health_rows = _channel_health_map()
    visible = _visible_installation_ids(user)
    unbound = _unbound_installation_ids()
    scoped_health = [r for r in health_rows.values()
                     if str(r.get("installation_id") or "") in visible]
    bound_health = [r for r in scoped_health
                    if str(r.get("installation_id") or "") not in unbound]
    return {
        "mode": mode,
        "active_engine": "new" if eng is not None else "idle",
        "instance_id": health.get("instance_id", ""),
        "running": bool(health.get("running")),
        "channels": int(health.get("channels", 0) or 0),
        "installations": {
            "active": counts.get("active", 0),
            "disabled": counts.get("disabled", 0),
            "revoked": counts.get("revoked", 0),
        },
        "scan_interval_sec": 30,
        "notify": _notify_stats(),
        "outbox": _outbox_status(),
        "channel_health": {
            "paused": sum(1 for r in bound_health if r.get("paused")),
            "firing": sum(1 for r in bound_health
                          if r.get("alert_state") == "firing"),
            "unbound": len(scoped_health) - len(bound_health),
            "tracked": len(scoped_health),
        },
    }


def _outbox_status() -> dict:
    try:
        from src.domains.runtime.public import outbox_counts, outbox_recent_undelivered
        return {
            "counts": outbox_counts(),
            "recent_undelivered": outbox_recent_undelivered(limit=20),
        }
    except Exception:
        return {"counts": {}, "recent_undelivered": []}


@router.get("/outbound")
def im_outbound(status: str = "", limit: int = 50,
                user: dict = Depends(get_current_user_or_api_key)):
    status = (status or "").strip().lower()
    if status and status not in ("pending", "sending", "sent", "failed", "expired"):
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "status 只支持 pending/sending/sent/failed/expired 或留空"})
    from src.domains.runtime.public import outbox_list_rows
    rows = outbox_list_rows(status=status, limit=limit)
    visible = _visible_installation_ids(user)
    rows = [r for r in rows if str(r.get("installation_id") or "") in visible]
    return {"outbound": rows, "total": len(rows)}


@router.post("/outbound/{out_track_id}/retry")
@audited
def im_outbound_retry(out_track_id: str,
                      user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.runtime.public import outbox_get_row, outbox_requeue_for_retry
    row = outbox_get_row(out_track_id)
    visible = _visible_installation_ids(user)
    if not row or str(row.get("installation_id") or "") not in visible:
        raise HTTPException(status_code=404, detail={
            "code": 404, "message": "outbox 行不存在", "out_track_id": out_track_id})
    if row.get("status") not in ("failed", "expired"):
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "只有 failed/expired 状态的行可以重发",
            "status": row.get("status")})
    ok = outbox_requeue_for_retry(out_track_id)
    if not ok:
        raise HTTPException(status_code=409, detail={
            "code": 409, "message": "重发失败（状态已变化）", "status": row.get("status")})
    log.info(f"IM outbox retry: {out_track_id} requeued by user={user.get('id')}")
    _audit_im(user, None, "outbound_retry", installation_id=str(row.get("installation_id") or ""),
              channel_type=str(row.get("channel_type") or ""),
              extra={"out_track_id": out_track_id, "kind": (row.get("payload") or {}).get("kind")})
    return {"out_track_id": out_track_id, "status": "pending", "requeued": True}


def _notify_stats() -> dict:
    try:
        from src.domains.runtime.public import notify_stats
        return notify_stats()
    except Exception:
        return {}


@router.get("/installations")
def im_installations(
    repo: str = "",
    user: dict = Depends(get_current_user_or_api_key),
):
    uid = str(user.get("id") or "")
    conn = _db_conn()
    try:
        rows = conn.execute(
            "SELECT id, channel_type, scope, owner_user_id, repo_key, config, status, "
            "updated_at FROM grape_t_channel_installation ORDER BY updated_at DESC"
        ).fetchall()
    finally:
        conn.close()

    local_connected = _connected_ids()
    lease_owners = _lease_connected_owners()
    connected = set(local_connected) | set(lease_owners)
    health_map = _channel_health_map()
    visible = _visible_installation_ids(user)
    out = []
    for r in rows or []:
        inst_id, ctype, scope, owner, repo_key, config, status, updated = r
        if str(inst_id or "") not in visible:
            continue
        scope = str(scope or "user")
        if scope == "user":
            if uid and str(owner or "") not in ("", uid):
                continue
        else:
            if repo:
                if str(repo_key or "") != repo:
                    continue
            else:
                try:
                    check_repo_access(user, str(repo_key or ""))
                except Exception:
                    continue
        health = health_map.get(str(inst_id)) or {}
        out.append({
            "installation_id": inst_id,
            "channel_type": ctype,
            "scope": scope,
            "owner_user_id": str(owner or ""),
            "repo_key": str(repo_key or ""),
            "config": _masked_config(config),
            "status": str(status or ""),
            "connected": inst_id in connected,
            "connected_on": str(_instance_id() if inst_id in local_connected
                                else lease_owners.get(str(inst_id), "")),
            "updated_at": str(updated or ""),
            "unbound": _wechat_unbound(ctype, config),
            "paused": bool(health.get("paused")),
            "last_pause_at": health.get("last_pause_at", ""),
            "next_retry_at": health.get("next_retry_at", ""),
            "health": health,
        })
    return {"installations": out, "total": len(out)}


def _wechat_unbound(channel_type: str, config: str) -> bool:
    from src.domains.runtime.public import wechat_installation_unbound as _impl
    return _impl(channel_type, config)


def _unbound_installation_ids() -> set[str]:
    conn = _db_conn()
    try:
        rows = conn.execute(
            "SELECT id, channel_type, config FROM grape_t_channel_installation"
        ).fetchall()
    finally:
        conn.close()
    return {str(r[0] or "") for r in rows or []
            if _wechat_unbound(r[1], r[2])}


def _channel_health_map() -> dict:
    try:
        from src.domains.runtime.public import channel_health_rows
        rows = channel_health_rows() or []
    except Exception as e:
        log.warning(f"IM channel health snapshot read failed: {e}")
        return {}
    return {str(r.get("installation_id") or ""): r for r in rows if isinstance(r, dict)}


def _visible_installation_ids(user: dict) -> set:
    uid = str(user.get("id") or "")
    conn = _db_conn()
    try:
        rows = conn.execute(
            "SELECT id, scope, owner_user_id, repo_key FROM grape_t_channel_installation"
        ).fetchall()
    finally:
        conn.close()
    access_cache: dict[str, bool] = {}
    out: set[str] = set()
    for r in rows or []:
        inst_id = str(r[0] or "")
        scope = str(r[1] or "user")
        owner = str(r[2] or "")
        repo_key = str(r[3] or "")
        if not inst_id:
            continue
        if scope == "user":
            if uid and owner not in ("", uid):
                continue
        else:
            key = repo_key or "<empty>"
            if key not in access_cache:
                try:
                    check_repo_access(user, repo_key)
                    access_cache[key] = True
                except Exception:
                    access_cache[key] = False
            if not access_cache.get(key):
                continue
        out.add(inst_id)
    return out


class RecoverBody(BaseModel):

    action: str = "retry_now"


@router.get("/channels/health")
def im_channel_health(user: dict = Depends(get_current_user_or_api_key)):
    rows = _channel_health_map()
    visible = _visible_installation_ids(user)
    unbound = _unbound_installation_ids()
    values = sorted((r for r in rows.values()
                     if str(r.get("installation_id") or "") in visible
                     and str(r.get("installation_id") or "") not in unbound),
                    key=lambda r: r.get("last_pause_at_ts") or 0.0, reverse=True)
    return {
        "channels": values,
        "total": len(values),
        "paused": sum(1 for r in values if r.get("paused")),
        "firing": sum(1 for r in values if r.get("alert_state") == "firing"),
        "unbound": len(visible & unbound),
    }


@router.post("/installations/{installation_id}/recover")
@audited
def im_installation_recover(installation_id: str, body: RecoverBody,
                            request: Request,
                            user: dict = Depends(get_current_user_or_api_key)):
    action = (body.action or "").strip().lower()
    if action not in ("relogin", "clear_pause", "retry_now"):
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "action 只支持 relogin / clear_pause / retry_now"})

    conn = _db_conn()
    try:
        row = conn.execute(
            "SELECT scope, owner_user_id, repo_key, channel_type "
            "FROM grape_t_channel_installation WHERE id=?",
            (installation_id,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "安装不存在"})
    scope, owner, repo_key, channel_type = [str(x or "") for x in row[:4]]
    uid = str(user.get("id") or "")
    if scope == "user" and owner and uid and owner != uid:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无权操作其他用户的安装"})
    if scope == "repo":
        check_repo_write_access(user, repo_key, "repo.settings.write")

    from src.domains.runtime.public import channel_health_rows, channel_recover_channel
    res = channel_recover_channel(installation_id, action, engine=_engine())
    if not res.get("ok") and res.get("reason") in ("engine_unavailable", "channel_not_running"):
        message = ("本进程没有 IM 引擎（恢复需在主控/引擎进程执行）"
                   if res.get("reason") == "engine_unavailable"
                   else "该渠道在当前进程没有运行中的连接（租约在其它主控或已让渡），请稍后重试")
        raise HTTPException(status_code=409, detail={
            "code": 409, "message": message, "installation_id": installation_id,
            "action": action, "reason": res.get("reason")})
    log.info(f"IM engine: recover {installation_id} action={action} "
             f"ok={res.get('ok')} reason={res.get('reason')} (by user={uid})")
    _audit_im(user, request, f"channel_{action}", installation_id=installation_id,
              channel_type=channel_type, scope=scope,
              extra={"ok": bool(res.get("ok")), "reason": str(res.get("reason") or "")})
    health = {}
    try:
        for item in channel_health_rows() or []:
            if str(item.get("installation_id") or "") == installation_id:
                health = item
                break
    except Exception as e:
        log.warning(f"IM channel health read after recover failed: {e}")
    return {"installation_id": installation_id, "channel_type": channel_type,
            "action": action, "ok": bool(res.get("ok")),
            "reason": str(res.get("reason") or ""),
            "health": health or res.get("health") or {}}


class NotifyPrefBody(BaseModel):
    master: bool | None = None
    kind_task: bool | None = None
    kind_awaiting: bool | None = None
    kind_pending_review: bool | None = None
    kind_done: bool | None = None
    kind_error: bool | None = None
    kind_handoff_alert: bool | None = None
    kind_pipeline_failed: bool | None = None


@router.get("/notify-prefs", operation_id="im_notify_prefs_get",
            summary="Get user notification preferences")
def im_notify_prefs_get(user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.runtime.public import notify_pref_get
    return notify_pref_get(user.get("id"))


@router.put("/notify-prefs", operation_id="im_notify_prefs_put",
            summary="Update user notification preferences")
@audited
def im_notify_prefs_put(body: NotifyPrefBody, request: Request,
                        user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.runtime.public import notify_pref_put
    fields = body.model_dump(exclude_unset=True)
    res = notify_pref_put(user.get("id"), fields)
    _audit_im(user, request, "notify_pref_update",
              extra={"fields": sorted(fields.keys())})
    return res


def _notify_repo_key_or_400(repo_key: str) -> str:
    from src.domains.runtime.public import notify_pref_normalize_repo_key
    try:
        return notify_pref_normalize_repo_key(repo_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": f"repo_key 无效: {exc}"}) from exc


@router.get("/notify-prefs/repos/{repo_key:path}",
            operation_id="im_notify_pref_repo_get",
            summary="Get repository notification override")
def im_notify_pref_repo_get(repo_key: str,
                            user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.runtime.public import notify_pref_get_repo
    rk = _notify_repo_key_or_400(repo_key)
    return notify_pref_get_repo(user.get("id"), rk)


@router.put("/notify-prefs/repos/{repo_key:path}",
            operation_id="im_notify_pref_repo_put",
            summary="Update repository notification override")
@audited
def im_notify_pref_repo_put(repo_key: str, body: NotifyPrefBody, request: Request,
                            user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.runtime.public import notify_pref_put
    rk = _notify_repo_key_or_400(repo_key)
    fields = body.model_dump(exclude_unset=True)
    res = notify_pref_put(user.get("id"), fields, rk)
    _audit_im(user, request, "notify_pref_repo_update", scope="user",
              extra={"repo_key": rk, "fields": sorted(fields.keys())})
    return res


@router.delete("/notify-prefs/repos/{repo_key:path}",
               operation_id="im_notify_pref_repo_delete",
               summary="Delete repository notification override")
@audited
def im_notify_pref_repo_delete(repo_key: str, request: Request,
                               user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.runtime.public import notify_pref_delete_repo, notify_pref_get_repo
    rk = _notify_repo_key_or_400(repo_key)
    deleted = notify_pref_delete_repo(user.get("id"), rk)
    _audit_im(user, request, "notify_pref_repo_delete", scope="user",
              extra={"repo_key": rk, "deleted": bool(deleted)})
    return {"deleted": bool(deleted), **notify_pref_get_repo(user.get("id"), rk)}


class NotifyTestBody(BaseModel):
    kind: str = "task"
    text: str = "这是一条多渠道通知测试。"
    repo_key: str = ""
    issue_number: int = 0


@router.post("/notify-test")
@audited
async def im_notify_test(body: NotifyTestBody, user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.runtime.public import notify_stats, notify_user
    from src.kernel.user_ids import norm_uid
    kind = body.kind if body.kind in ("task", "awaiting", "pending_review", "done", "error") else "task"
    res = await notify_user(norm_uid(user.get("id") or 0), kind,
                            (body.text or "这是一条多渠道通知测试。"),
                            repo_key=body.repo_key, issue_number=body.issue_number,
                            dedupe=False)
    return {"ok": bool(res.get("sent")), **res, "stats": notify_stats()}


@router.put("/installations/{installation_id}")
@audited
def im_set_installation_status(installation_id: str, body: InstallationStatusBody,
                               request: Request,
                               user: dict = Depends(get_current_user_or_api_key)):
    new_status = (body.status or "").strip().lower()
    if new_status not in ("active", "disabled"):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "status 只支持 active / disabled"})

    conn = _db_conn()
    try:
        row = conn.execute(
            "SELECT scope, owner_user_id, repo_key FROM grape_t_channel_installation WHERE id=?",
            (installation_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "安装不存在"})
        scope, owner, repo_key = str(row[0] or "user"), str(row[1] or ""), str(row[2] or "")
        uid = str(user.get("id") or "")
        if scope == "user" and owner and uid and owner != uid:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权操作其他用户的安装"})
        if scope == "repo":
            check_repo_write_access(user, repo_key, "repo.settings.write")
        conn.execute(
            "UPDATE grape_t_channel_installation SET status=?, updated_at=datetime('now') WHERE id=?",
            (new_status, installation_id),
        )
        conn.commit()
    finally:
        conn.close()
    log.info(f"IM engine: installation {installation_id} status -> {new_status} (by user={user.get('id')})")
    _audit_im(user, request, f"installation_{new_status}",
              installation_id=installation_id, channel_type="", scope="")
    return {"installation_id": installation_id, "status": new_status}




class DingtalkCardSetupBody(BaseModel):
    installation_id: str
    template_id: str = ""


def _load_dingtalk_install(conn, installation_id: str, user: dict, *,
                           require_write: bool = False) -> dict:
    row = conn.execute(
        "SELECT channel_type, scope, owner_user_id, repo_key, config "
        "FROM grape_t_channel_installation WHERE id=?", (installation_id,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "安装不存在"})
    ctype, scope, owner, repo_key, raw = [str(x) for x in row[:4]] + [row[4]]
    if ctype != "dingtalk":
        raise HTTPException(status_code=400, detail={"code": 400,
                                                     "message": "该安装不是钉钉渠道"})
    uid = str(user.get("id") or "")
    if scope == "user" and owner and uid and owner != uid:
        raise HTTPException(status_code=403, detail={"code": 403,
                                                     "message": "无权操作其他用户的安装"})
    if scope == "repo":
        if require_write:
            check_repo_write_access(user, repo_key, "repo.settings.write")
        else:
            check_repo_access(user, repo_key)
    try:
        cfg = json.loads(raw or "{}")
    except Exception:
        cfg = {}
    return cfg if isinstance(cfg, dict) else {}


def _card_setup_view(installation_id: str, cfg: dict) -> dict:
    cards = cfg.get("dingtalk_cards") if isinstance(cfg.get("dingtalk_cards"), dict) else {}
    tpl = str((cards or {}).get("card") or "")
    return {
        "installation_id": installation_id,
        "channel_type": "dingtalk",
        "template_id": tpl,
        "configured": bool(tpl),
        "enabled": bool(tpl and cfg.get("cards_enabled")),
        "mode": "interactive" if (tpl and cfg.get("cards_enabled")) else "action_card",
    }


@router.get("/dingtalk/card-setup")
def im_dingtalk_card_setup(
    installation_id: str = Query(..., description="钉钉安装 id"),
    user: dict = Depends(get_current_user_or_api_key),
):
    conn = _db_conn()
    try:
        cfg = _load_dingtalk_install(conn, installation_id, user)
    finally:
        conn.close()
    return _card_setup_view(installation_id, cfg)


@router.post("/dingtalk/card-setup")
@audited
async def im_dingtalk_card_setup_save(
    body: DingtalkCardSetupBody,
    request: Request,
    user: dict = Depends(get_current_user_or_api_key),
):
    conn = _db_conn()
    try:
        cfg = _load_dingtalk_install(conn, body.installation_id, user, require_write=True)
        tpl = (body.template_id or "").strip()
        if tpl:
            app_id = str(cfg.get("app_id") or "")
            secret = str(cfg.get("app_secret") or "")
            if not app_id or not secret:
                raise HTTPException(status_code=400, detail={
                    "code": 400, "message": "安装缺少 app_id/app_secret，先把钉钉应用凭证配好"})
            from src.domains.runtime.public import dingtalk_card_client, new_out_track_id
            client = dingtalk_card_client(app_id, secret)
            ok, data = await client.create_instance(
                tpl, new_out_track_id("probe"), {"title": "grape", "body_md": "card probe"})
            if not ok:
                status = data.get("status")
                hint = ("应用未开通「互动卡片实例写权限」，或模板未发布/ID 不属于本应用"
                        if status in (401, 403) or not status
                        else "模板 ID 不正确或卡片平台侧未发布")
                raise HTTPException(status_code=400, detail={
                    "code": 400, "message": "模板/权限校验失败", "hint": hint,
                    "upstream": data})
            cfg["dingtalk_cards"] = {"card": tpl}
            cfg["cards_enabled"] = True
        else:
            cfg["dingtalk_cards"] = {"card": str((cfg.get("dingtalk_cards") or {}).get("card") or "")}
            cfg["cards_enabled"] = False

        from src.domains.runtime.public import installation_fingerprint, set_card_mode_file
        conn.execute(
            "UPDATE grape_t_channel_installation SET config=?, config_fingerprint=?, "
            "updated_at=datetime('now') WHERE id=?",
            (json.dumps(cfg, ensure_ascii=False), installation_fingerprint(cfg), body.installation_id),
        )
        conn.commit()
        enabled_other = False
        if not body.template_id.strip():
            for (raw_cfg,) in conn.execute(
                    "SELECT config FROM grape_t_channel_installation WHERE channel_type='dingtalk' "
                    "AND status='active'"):
                try:
                    _c = json.loads(raw_cfg or "{}")
                except Exception:
                    continue
                if isinstance(_c, dict) and _c.get("cards_enabled") and _c.get("dingtalk_cards"):
                    enabled_other = True
                    break
        set_card_mode_file(bool(body.template_id.strip()) or enabled_other)
    finally:
        conn.close()
    log.info(f"IM dingtalk card setup: inst={body.installation_id} tpl={body.template_id or '-'} "
             f"enabled={bool(body.template_id)} by user={user.get('id')}")
    _audit_im(user, request, "dingtalk_card_setup", installation_id=body.installation_id,
              channel_type="dingtalk",
              extra={"configured": bool((body.template_id or "").strip())})
    out = _card_setup_view(body.installation_id, cfg)
    out["effective_within_sec"] = 30
    return out
