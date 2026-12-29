from __future__ import annotations
from src.kernel.audit.decorators import audited

import json

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from src.api.deps import get_current_user_or_api_key, check_repo_access, check_repo_write_access
from src.kernel.config import log

router = APIRouter(prefix="/api/im", tags=["im"])


class InstallationStatusBody(BaseModel):
    status: str


def _audit_im(user: dict, request: Request | None, action: str, *,
              installation_id: str = "", channel_type: str = "", scope: str = "",
              extra: dict | None = None) -> None:
    try:
        from src.domains.mgmt.public import log_audit as auth_audit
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
        auth_audit("im_installation_change",
                             user_id=str(user.get("id") or ""),
                             operator_id=str(user.get("id") or ""),
                             ip=ip, detail=detail)
    except Exception as e:
        log.warning(f"IM audit log failed (action={action}): {e}")


def _mgmt_public():
    from src.domains.mgmt import public as _pub
    return _pub


def _engine():
    import sys as _sys
    for _mn in ("src.api.grape_server", "src.api.main"):
        _m = _sys.modules.get(_mn)
        if _m is not None:
            _ie = getattr(_m, "im_engine", None)
            if _ie is not None:
                return _ie
    from src.api import main as _main_mod
    return getattr(_main_mod, "im_engine", None)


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


def _wechat_binding_incomplete(channel_type: str, raw: str) -> bool:
    from src.domains.runtime.public import wechat_installation_unbound as _impl
    return _impl(channel_type, raw)


def _connected_ids() -> set:
    eng = _engine()
    sup = getattr(eng, "supervisor", None) if eng else None
    try:
        return set(sup._channels) if sup else set()
    except Exception:
        return set()


def _local_instance_id() -> str:
    eng = _engine()
    return str(getattr(eng, "instance_id", "") or "") if eng else ""


def _lease_connected_owners() -> dict:
    try:
        owners = _mgmt_public().live_channel_lease_owners()
    except Exception as e:
        log.warning(f"IM lease snapshot read failed: {e}")
        return {}
    return {str(i): str(o) for i, o in (owners or {}).items()}


@router.get("/status")
def im_engine_status(user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.runtime.im import engine_wiring
    eng = _engine()
    mode = engine_wiring.engine_mode()
    health = {}
    if eng is not None:
        try:
            health = eng.health()
        except Exception:
            health = {}
    mgmt = _mgmt_public()
    counts = {str(r[0]): int(r[1]) for r in mgmt.installation_status_counts_any()}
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
    }


def _notify_stats() -> dict:
    try:
        from src.domains.runtime.im.notify import stats
        return stats()
    except Exception:
        return {}


@router.get("/installations")
def im_installations(
    repo: str = "",
    user: dict = Depends(get_current_user_or_api_key),
):
    uid = str(user.get("id") or "")
    rows = _mgmt_public().installation_list_any()

    local_connected = _connected_ids()
    lease_owners = _lease_connected_owners()
    connected = local_connected | set(lease_owners)
    out = []
    for r in rows or []:
        inst_id, ctype, scope, owner, repo_key, config, status, updated = r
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
        out.append({
            "installation_id": inst_id,
            "channel_type": ctype,
            "scope": scope,
            "owner_user_id": str(owner or ""),
            "repo_key": str(repo_key or ""),
            "config": _masked_config(config),
            "status": str(status or ""),
            "connected": inst_id in connected,
            "connected_on": str(_local_instance_id() if inst_id in local_connected
                                else lease_owners.get(inst_id, "")),
            "updated_at": str(updated or ""),
            "unbound": _wechat_binding_incomplete(ctype, config),
        })
    return {"installations": out, "total": len(out)}


class NotifyTestBody(BaseModel):
    kind: str = "task"
    text: str = "这是一条多渠道通知测试。"
    repo_key: str = ""
    issue_number: int = 0


@router.post("/notify-test")
@audited
async def im_notify_test(body: NotifyTestBody, user: dict = Depends(get_current_user_or_api_key)):
    from src.domains.runtime.im.notify import notify_user, stats
    from src.kernel.user_ids import norm_uid
    kind = body.kind if body.kind in ("task", "awaiting", "pending_review", "done", "error") else "task"
    from src.kernel.user_ids import norm_uid
    res = await notify_user(norm_uid(user.get("id") or 0), kind,
                            (body.text or "这是一条多渠道通知测试。"),
                            repo_key=body.repo_key, issue_number=body.issue_number,
                            dedupe=False)
    out = dict(res)
    out["ok"] = bool(res.get("sent"))
    out["stats"] = stats()
    return out


@router.put("/installations/{installation_id}")
@audited
def im_set_installation_status(installation_id: str, body: InstallationStatusBody,
                               request: Request,
                               user: dict = Depends(get_current_user_or_api_key)):
    new_status = (body.status or "").strip().lower()
    if new_status not in ("active", "disabled"):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "status 只支持 active / disabled"})

    mgmt = _mgmt_public()
    row = mgmt.installation_owner_by_id_any(installation_id)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "安装不存在"})
    scope, owner, repo_key = str(row[0] or "user"), str(row[1] or ""), str(row[2] or "")
    uid = str(user.get("id") or "")
    if scope == "user" and owner and uid and owner != uid:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无权操作其他用户的安装"})
    if scope == "repo":
        check_repo_write_access(user, repo_key, "repo.settings.write")
    mgmt.installation_set_status_any(new_status, installation_id)
    log.info(f"IM engine: installation {installation_id} status -> {new_status} (by user={user.get('id')})")
    _audit_im(user, request, f"installation_{new_status}",
              installation_id=installation_id, channel_type="", scope="")
    return {"installation_id": installation_id, "status": new_status}




class DingtalkCardSetupBody(BaseModel):
    installation_id: str
    template_id: str = ""


def _load_dingtalk_install(installation_id: str, user: dict, *,
                           require_write: bool = False) -> dict:
    row = _mgmt_public().installation_detail_by_id_any(installation_id)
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
    cfg = _load_dingtalk_install(installation_id, user)
    return _card_setup_view(installation_id, cfg)


@router.post("/dingtalk/card-setup")
@audited
async def im_dingtalk_card_setup_save(
    body: DingtalkCardSetupBody,
    request: Request,
    user: dict = Depends(get_current_user_or_api_key),
):
    mgmt = _mgmt_public()
    cfg = _load_dingtalk_install(body.installation_id, user, require_write=True)
    tpl = (body.template_id or "").strip()
    if tpl:
        app_id = str(cfg.get("app_id") or "")
        secret = str(cfg.get("app_secret") or "")
        if not app_id or not secret:
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": "安装缺少 app_id/app_secret，先把钉钉应用凭证配好"})
        from src.domains.runtime.im.adapters.dingtalk.cards import DingtalkCardClient, new_out_track_id
        client = DingtalkCardClient(app_id, secret)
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

    from src.domains.runtime.im.engine.supervisor import fingerprint
    from src.domains.runtime.im.adapters.dingtalk.cards import set_card_mode_file
    mgmt.installation_set_config_and_fingerprint_any(
        json.dumps(cfg, ensure_ascii=False), fingerprint(cfg), body.installation_id)
    enabled_other = False
    if not body.template_id.strip():
        for (raw_cfg,) in mgmt.installation_active_configs_by_type_any("dingtalk"):
            try:
                _c = json.loads(raw_cfg or "{}")
            except Exception:
                continue
            if isinstance(_c, dict) and _c.get("cards_enabled") and _c.get("dingtalk_cards"):
                enabled_other = True
                break
    set_card_mode_file(bool(body.template_id.strip()) or enabled_other)
    log.info(f"IM dingtalk card setup: inst={body.installation_id} tpl={body.template_id or '-'} "
             f"enabled={bool(body.template_id)} by user={user.get('id')}")
    _audit_im(user, request, "dingtalk_card_setup", installation_id=body.installation_id,
              channel_type="dingtalk",
              extra={"configured": bool((body.template_id or "").strip())})
    out = _card_setup_view(body.installation_id, cfg)
    out["effective_within_sec"] = 30
    return out
