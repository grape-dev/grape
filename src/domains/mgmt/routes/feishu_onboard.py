from src.kernel.audit.decorators import audited

import asyncio

import time

import uuid

from datetime import datetime

from fastapi import APIRouter, HTTPException, Depends, Query

from pydantic import BaseModel

from src.api.deps import require_no_session_token

from src.kernel.config import log

router = APIRouter(prefix="/api/feishu/onboard", tags=["feishu-onboard"])

_STATUS_PENDING = "pending"

_STATUS_WAITING = "waiting_confirm"

_STATUS_CONNECTED = "connected"

_STATUS_FAILED = "failed"

STALE_TTL = 600

_TASKS: dict[str, asyncio.Task] = {}

_ADDONS = {
    "scopes": {
        "tenant": [
            "im:message:send_as_bot",
            "im:chat:readonly",
            "contact:user.base:readonly",
        ],
    },
    "events": {
        "items": {
            "tenant": ["im.message.receive_v1"],
        },
    },
}

class StartBody(BaseModel):
    bot_type: str = "chat_bot"
    repo_key: str = ""

def _create_task(task_id: str, bot_type: str, repo_key: str, user_id: str):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO feishu_onboard_task (task_id, bot_type, repo_key, user_id, status) VALUES (?,?,?,?,?)",
            (task_id, bot_type, repo_key, user_id, _STATUS_PENDING),
        )
        db.commit()

def _update_task(task_id: str, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    vals = list(fields.values())
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(f"UPDATE feishu_onboard_task SET {cols} WHERE task_id=?", (*vals, task_id))
        db.commit()

def _get_task(task_id: str) -> dict | None:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT task_id, bot_type, repo_key, user_id, status, app_id, app_secret, qr_url, expire_in, error FROM feishu_onboard_task WHERE task_id=?",
            (task_id,),
        )
        row = c.fetchone()
    if not row:
        return None
    return {
        "task_id": row[0], "bot_type": row[1], "repo_key": row[2], "user_id": row[3],
        "status": row[4], "app_id": row[5] or "", "app_secret": row[6] or "",
        "qr_url": row[7] or "", "expire_in": row[8] or 0, "error": row[9] or "",
    }

def _on_qr(task_id: str, info: dict):
    _update_task(
        task_id,
        status=_STATUS_WAITING,
        qr_url=info.get("url", "") or "",
        expire_in=int(info.get("expire_in", 0) or 0),
    )
    log.info(f"Feishu onboard: QR ready for task={task_id}, expire_in={info.get('expire_in')}")

def _apply_chat_credentials(user_id: str, app_id: str, app_secret: str) -> tuple[str, str]:
    from src.domains.runtime.public import (get_active_installation, im_db_connection,
                                            revoke_installation, sync_installation)
    _inst = get_active_installation("user", owner_user_id=str(user_id)) or {}
    old_app_id = str((_inst.get("config") or {}).get("app_id", "") or "")

    _conn = im_db_connection()
    try:
        _holders = _conn.execute(
            "SELECT scope, owner_user_id FROM grape_t_channel_installation "
            "WHERE legacy_app_id=? AND status='active'", (app_id,)).fetchall()
    finally:
        _conn.close()
    if any(str(r[0]) == "repo" for r in _holders):
        return "该凭证已被 VOD Agent 使用，不能同时绑定 Chat Agent 和 VOD Agent", old_app_id
    if any(str(r[0]) == "user" and str(r[1]) != str(user_id) for r in _holders):
        return "该凭证已被其他用户使用，不能重复绑定", old_app_id

    if old_app_id and old_app_id != app_id:
        from src.kernel.domain_read import runtime_lib as _rt_lib_cc
        from src.kernel import cross_write as _xw_cc
        from src.domains.runtime import public as _rt_public_cc
        _cc_done = False
        _rt_cc = _rt_lib_cc(foreign_only=True)
        if _rt_cc is not None:
            _rt_cc_ok = _rt_cc
            _cc_done = _xw_cc.submit_if_lib(
                _rt_cc_ok, "runtime", "chat_conversations_delete",
                f"chat-conv-del:{old_app_id}", {"im_channel_id": old_app_id},
                lambda: _rt_cc_ok.delete_chat_conversations(old_app_id), log)
        if not _cc_done:
            _rt_public_cc.chat_conversations_delete_by_im_channel_any(old_app_id)
        log.info(f"Feishu onboard: replaced old app_id={old_app_id[:20]} with {app_id[:20]}")
    try:
        if sync_installation("user", owner_user_id=str(user_id),
                             app_id=app_id, app_secret=app_secret):
            log.info(f"Feishu onboard: grape_t_channel_installation synced (user={user_id})")
        if old_app_id and old_app_id != app_id:
            revoke_installation("user", owner_user_id=str(user_id), app_id=old_app_id)
    except Exception as e:
        log.warning(f"Feishu onboard: sync grape_t_channel_installation failed: {e}")
        return "写入 IM 安装失败，请重试", old_app_id
    return "", old_app_id

def _apply_vod_credentials(repo_key: str, app_id: str, app_secret: str) -> tuple[str, str]:
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    import uuid
    from src.domains.runtime import public as _rt_public_av
    from src.domains.runtime.public import (get_active_installation, im_db_connection,
                                            revoke_installation, sync_installation)
    _inst = get_active_installation("repo", repo_key=repo_key) or {}
    old_app_id = str((_inst.get("config") or {}).get("app_id", "") or "")

    _conn = im_db_connection()
    try:
        _holders = _conn.execute(
            "SELECT scope FROM grape_t_channel_installation WHERE legacy_app_id=? AND status='active'",
            (app_id,)).fetchall()
    finally:
        _conn.close()
    if any(str(r[0]) == "user" for r in _holders):
        return "该凭证已被 Chat Agent 使用，不能同时绑定 VOD Agent 和 Chat Agent", old_app_id

    old_session_id = _rt_public_av.vod_session_id_by_repo_any(repo_key)
    from src.kernel.domain_read import runtime_lib as _rt_lib_av
    from src.kernel import cross_write as _xw_av
    _rt_av = _rt_lib_av(foreign_only=True)
    if old_app_id and old_app_id != app_id and old_session_id:
        _av_del = False
        if _rt_av is not None:
            _rt_av_ok = _rt_av
            _av_del = _xw_av.submit_if_lib(
                _rt_av_ok, "runtime", "vod_conversations_delete",
                f"vod-conv-del:{old_session_id}", {"agent_session_ids": [str(old_session_id)]},
                lambda: _rt_av_ok.delete_vod_conversations(
                    agent_session_ids=[str(old_session_id)]), log)
        if not _av_del:
            _rt_public_av.vod_conversation_delete_by_session_any(old_session_id)
        log.info(f"Feishu onboard: replaced vod app_id={old_app_id[:20]} with {app_id[:20]}")
    if not old_session_id:
        _new_sid = str(uuid.uuid4())
        _av_ins = False
        if _rt_av is not None:
            _rt_av_ok2 = _rt_av
            _av_ins = _xw_av.submit_if_lib(
                _rt_av_ok2, "runtime", "agent_session_ensure",
                f"agent-session:{_new_sid}",
                {"session_id": _new_sid, "repo_key": repo_key, "agent_type": "vod",
                 "status": "idle"},
                lambda: _rt_av_ok2.ensure_agent_session(_new_sid, repo_key, "vod", "idle"),
                log)
        if not _av_ins:
            _rt_public_av.vod_agent_session_ensure_any(_new_sid, repo_key)
    try:
        if sync_installation("repo", repo_key=repo_key,
                             app_id=app_id, app_secret=app_secret):
            log.info(f"Feishu onboard: grape_t_channel_installation synced (repo={repo_key})")
        if old_app_id and old_app_id != app_id:
            revoke_installation("repo", repo_key=repo_key, app_id=old_app_id)
    except Exception as e:
        log.warning(f"Feishu onboard: sync grape_t_channel_installation failed: {e}")
        return "写入 IM 安装失败，请重试", old_app_id
    return "", old_app_id

async def _connect_bot(bot_type: str, repo_key: str, app_id: str, app_secret: str, old_app_id: str):
    try:
        from src.api.main import bot_manager
        if bot_manager and bot_manager.api:
            if old_app_id and old_app_id != app_id:
                await bot_manager.remove_bot(old_app_id)
                log.info(f"Feishu onboard: removed old bot {old_app_id[:20]}")
            await bot_manager.add_bot(app_id, app_secret, bot_type=bot_type)
            log.info(f"Feishu onboard: added bot {app_id[:20]} ({bot_type})")
    except Exception as e:
        log.warning(f"Feishu onboard add_bot failed: {e}")


async def _run_registration(task_id: str, bot_type: str, repo_key: str, user_id: str, username: str = ""):
    try:
        import lark_oapi as lark
        app_name = "Grape VOD助手" if bot_type == "vod_bot" else "Grape个人助手"
        result = await lark.aregister_app(
            on_qr_code=lambda info: _on_qr(task_id, info),
            addons=_ADDONS,
            app_preset={"name": app_name, "desc": "由 Grape DevOps 平台自动创建并绑定"},
        )
        app_id = result.get("client_id", "")
        app_secret = result.get("client_secret", "")
        open_id = (result.get("user_info") or {}).get("open_id", "")

        if bot_type == "vod_bot":
            err, old_app_id = _apply_vod_credentials(repo_key, app_id, app_secret)
        else:
            err, old_app_id = _apply_chat_credentials(user_id, app_id, app_secret)

        if err:
            _update_task(task_id, status=_STATUS_FAILED, error=err,
                         finished_at=datetime.now().isoformat())
            log.warning(f"Feishu onboard failed: task={task_id} err={err}")
            return

        if open_id and username:
            feishu_name = ""
            try:
                from src.domains.runtime.public import bot_context, feishu_client
                _api = feishu_client()
                _n = await _api.get_user_name(
                    bot_context(app_id=app_id, app_secret=app_secret, bot_type="chat_bot"),
                    open_id, user_id_type="open_id")
                if _n and isinstance(_n, str):
                    feishu_name = _n
            except Exception as e:
                log.warning(f"Feishu onboard: get feishu_name failed: {e}")
            try:
                from src.kernel.session_manager import bind_feishu_identity
                bind_feishu_identity(user_id, open_id, feishu_name=feishu_name,
                                     app_id=app_id)
                log.info(f"Feishu onboard: bound open_id for {username} (task={task_id[:8]})")
            except Exception as e:
                log.warning(f"Feishu onboard: bind open_id failed: {e}")

        _update_task(task_id, status=_STATUS_CONNECTED, app_id=app_id, app_secret=app_secret,
                     finished_at=datetime.now().isoformat())
        await _connect_bot(bot_type, repo_key, app_id, app_secret, old_app_id)
        log.info(f"Feishu onboard success: task={task_id} app_id={app_id[:20]}")
    except Exception as e:
        _update_task(task_id, status=_STATUS_FAILED, error=str(e),
                     finished_at=datetime.now().isoformat())
        log.warning(f"Feishu onboard exception: task={task_id} err={e}")
    finally:
        _TASKS.pop(task_id, None)

def _guard_active_onboard(user_id) -> None:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT task_id, created_at FROM feishu_onboard_task "
            "WHERE user_id=? AND status IN ('pending','waiting_confirm') "
            "ORDER BY created_at ASC LIMIT 1",
            (user_id,),
        )
        active = c.fetchone()
        if active:
            old_task_id, old_created = active[0], active[1]
            stale = False
            try:
                _cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - STALE_TTL))
                stale = bool(old_created) and old_created < _cutoff
            except Exception:
                stale = False
            if not stale:
                raise HTTPException(status_code=409, detail={
                    "code": 409,
                    "message": "已有扫码配置正在进行，请稍候",
                    "task_id": old_task_id,
                })
            _update_task(old_task_id, status=_STATUS_FAILED,
                         error="stale onboard expired (auto-closed)",
                         finished_at=datetime.now().isoformat())
            log.info(f"Feishu onboard start: auto-closed stale task {old_task_id} "
                     f"(created_at={old_created}, >STALE_TTL={STALE_TTL}s)")



def _guard_and_create_task(user_id, task_id, bot_type, repo_key) -> None:
    from src.kernel.session_manager import db_lock
    with db_lock:
        _guard_active_onboard(user_id)
        _create_task(task_id, bot_type, repo_key, user_id)


@router.post("/start", operation_id="feishu_onboard_start", summary="Start Feishu scan onboarding", description="Creates a scan-onboarding task and returns task_id; poll status for the QR/result.")
@audited
async def start_onboard(body: StartBody, user: dict = Depends(require_no_session_token)):
    if body.bot_type not in ("chat_bot", "vod_bot"):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "bot_type 仅支持 chat_bot / vod_bot"})
    if body.bot_type == "vod_bot" and not body.repo_key:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "vod_bot 需要 repo_key"})

    task_id = uuid.uuid4().hex
    await asyncio.to_thread(_guard_and_create_task, user["id"], task_id,
                            body.bot_type, body.repo_key)
    task = asyncio.create_task(_run_registration(task_id, body.bot_type, body.repo_key,
                                                 user["id"], user.get("username", "")))
    _TASKS[task_id] = task
    log.info(f"Feishu onboard start: task={task_id} bot_type={body.bot_type} user={user['id']}")
    return {"task_id": task_id, "status": _STATUS_PENDING}

@router.get("/status", operation_id="feishu_onboard_status", summary="Get Feishu onboarding status", description="Queries the scan-onboarding task status.")
def onboard_status(task_id: str = Query(...), user: dict = Depends(require_no_session_token)):
    t = _get_task(task_id)
    if not t:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "任务不存在"})
    if str(t["user_id"] or "") != str(user["id"] or ""):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无权查看该任务"})
    return {
        "task_id": t["task_id"],
        "status": t["status"],
        "qr_url": t["qr_url"],
        "expire_in": t["expire_in"],
        "app_id": t["app_id"],
        "app_secret_exists": bool(t["app_secret"]),
        "error": t["error"],
    }

class CancelBody(BaseModel):
    task_id: str = ""

@router.post("/cancel", operation_id="feishu_onboard_cancel", summary="Cancel Feishu onboarding", description="Cancels an in-progress scan task. connected tasks cancel idempotently without affecting saved config.")
@audited
def cancel_onboard(body: CancelBody, user: dict = Depends(require_no_session_token)):
    t = _get_task(body.task_id)
    if not t or str(t["user_id"] or "") != str(user["id"] or ""):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "任务不存在"})
    if t["status"] in (_STATUS_CONNECTED, _STATUS_FAILED):
        return {"message": "任务已结束，无需取消", "status": t["status"]}
    task = _TASKS.pop(body.task_id, None)
    if task and not task.done():
        task.cancel()
    _update_task(body.task_id, status=_STATUS_FAILED, error="用户取消",
                 finished_at=datetime.now().isoformat())
    log.info(f"Feishu onboard cancel: task={body.task_id} user={user['id']}")
    return {"message": "已取消", "status": _STATUS_FAILED}
