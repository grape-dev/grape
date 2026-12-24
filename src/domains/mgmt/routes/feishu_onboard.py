"""飞书扫码一键创建应用 — OAuth 2.0 Device Authorization Grant (RFC 8628)

基于 lark-oapi 的 `aregister_app`：用户扫码创建飞书应用，自动获取 app_id/app_secret，
替代「手动创建应用 + 手动粘贴凭据」。创建成功后落库并动态建立 WS 长连接。

流程：start → 后台 asyncio task 运行 aregister_app → on_qr_code 回调写入 qr_url →
用户扫码确认 → SDK 返回 {client_id, client_secret, user_info} → 落库 + add_bot。

对应设计文档：docs/new-version2/feishu-qr-app-onboarding-plan.md
"""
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

# 进行中任务最大存活秒数：超过即视为 stale（用户可能已离开/二维码过期/进程重启丢协程），
# start 时自动作废并放行新任务，杜绝「waiting_confirm 永久滞留阻塞再扫码」。
# （docs/weekly-08/feishu-onboard-409-confirm-restart-design.md §1.3）
STALE_TTL = 600  # 10 分钟

# 后台任务注册表（进程内；跨进程状态以 DB 行为准，cancel 仅在同进程生效）
_TASKS: dict[str, asyncio.Task] = {}

# 预填权限/事件订阅：与 src/domains/runtime/im/feishu_async.py 实际调用对齐
# 注意：addons 仅允许 scopes/events/callbacks 三个顶层键（lark-oapi 1.7.0 实测
# _normalize_addons 会拒绝 preset 等额外键并抛 ValueError）。平台默认即为基础模板，
# 因此不传 preset 等价于保留平台基础模板；敏感配置（事件 URL/security）不走 addons。
_ADDONS = {
    "scopes": {
        "tenant": [
            "im:message:send_as_bot",  # 发送消息（reply_text / reply_card / send_card_to_user）
            "im:chat:readonly",        # 读取群成员（get_chat_members 需要）
            "contact:user.base:readonly",  # 获取用户基本信息（get_user_name 取 feishu_name 需要，
                                           # feishu-app-scoped-openid-fix.md §2.4）
        ],
    },
    "events": {
        "items": {
            "tenant": ["im.message.receive_v1"],  # 项目唯一消费事件
        },
    },
}

class StartBody(BaseModel):
    bot_type: str = "chat_bot"  # chat_bot | vod_bot
    repo_key: str = ""

def _create_task(task_id: str, bot_type: str, repo_key: str, user_id: str):  # D105：uuid 字符串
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
    """SDK 二维码就绪回调（同步）：写入 qr_url + expire_in，状态 → waiting_confirm"""
    _update_task(
        task_id,
        status=_STATUS_WAITING,
        qr_url=info.get("url", "") or "",
        expire_in=int(info.get("expire_in", 0) or 0),
    )
    log.info(f"Feishu onboard: QR ready for task={task_id}, expire_in={info.get('expire_in')}")

def _apply_chat_credentials(user_id: str, app_id: str, app_secret: str) -> tuple[str, str]:  # D105：uuid 字符串
    """Chat Agent 落库（A2 收尾）：只写 grape_t_channel_installation，legacy 表不再读写。

    返回 (error_msg, old_app_id)。error_msg 非空表示校验/写入失败。
    """
    from src.domains.runtime.public import (get_active_installation, im_db_connection,
                                            revoke_installation, sync_installation)
    _inst = get_active_installation("user", owner_user_id=str(user_id)) or {}
    old_app_id = str((_inst.get("config") or {}).get("app_id", "") or "")

    # 强约束：一个 app_id 全局唯一（查 active 安装行：repo 轨=VOD 占用，user 轨他人=被占用）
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
        # P3-5g：chat_conversations 在 runtime 域；lib 可用走跨域写（outbox），否则走
        # runtime 任意拓扑原语 —— 调用点不再留 SQL，也不再在此处持 db_lock 发语句。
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
    """VOD Agent 落库（A2 收尾）：只写 grape_t_channel_installation；devops 行只用来挂会话。

    repo_key 统一经 to_repo_key 归一化；若无该 repo 的 vod 配置行则建一行占位，
    凭证本身在 grape_t_channel_installation。
    返回 (error_msg, old_app_id)。
    """
    from src.kernel.repo_key import to_repo_key
    repo_key = to_repo_key(repo_key)
    import uuid
    from src.domains.runtime import public as _rt_public_av
    from src.domains.runtime.public import (get_active_installation, im_db_connection,
                                            revoke_installation, sync_installation)
    _inst = get_active_installation("repo", repo_key=repo_key) or {}
    old_app_id = str((_inst.get("config") or {}).get("app_id", "") or "")

    # 类型独占校验：该 app_id 是否已被 user 轨（Chat）的 active 安装占用
    _conn = im_db_connection()
    try:
        _holders = _conn.execute(
            "SELECT scope FROM grape_t_channel_installation WHERE legacy_app_id=? AND status='active'",
            (app_id,)).fetchall()
    finally:
        _conn.close()
    if any(str(r[0]) == "user" for r in _holders):
        return "该凭证已被 Chat Agent 使用，不能同时绑定 VOD Agent 和 Chat Agent", old_app_id

    # devops_agent_session 在 runtime 域：读 id 一律走任意拓扑原语。
    # 原实现的 lib 分支把「游标变量 c」覆盖成结果行、`row` 从未赋值 → 独立 DSN 拓扑下
    # `row[0]` 必 UnboundLocalError（被外层 except 吞成「扫码配置失败」）；兜底 SQL 侧
    # 又在进程主库上查不存在的外域表（视图 0 → 1146）。两条路在独立拓扑下都不可用。
    old_session_id = _rt_public_av.vod_session_id_by_repo_any(repo_key)
    # P3-5g：devops_agent_session / vod_conversations 在 runtime 域；lib 可用走跨域写
    # （outbox），否则走 runtime 任意拓扑原语。删除与新建互斥（新建仅在无会话行时），
    # 两者各自幂等，故不需要跨语句事务。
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
    """通过 BotManager 动态建连（换绑时先移除旧 bot）。"""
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


async def _run_registration(task_id: str, bot_type: str, repo_key: str, user_id: str, username: str = ""):  # D105：uuid 字符串
    """后台运行 aregister_app 全流程。"""
    try:
        import lark_oapi as lark
        # 按 bot_type 区分飞书 App 使用名：chat_bot=个人助手；vod_bot=VOD 助手
        app_name = "Grape VOD助手" if bot_type == "vod_bot" else "Grape个人助手"
        result = await lark.aregister_app(
            on_qr_code=lambda info: _on_qr(task_id, info),
            addons=_ADDONS,
            app_preset={"name": app_name, "desc": "由 Grape DevOps 平台自动创建并绑定"},
        )
        app_id = result.get("client_id", "")
        app_secret = result.get("client_secret", "")
        # 扫码者（授权用户）的个人飞书 open_id：SDK 在 request_user_info=open_id 时返回，
        # 用于回填 unified_user_mapping.feishu_open_id，使任务/onboarding 飞书通知可用
        #（见 task-conversation-role-fix.md §9）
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

        # 扫码即绑定个人飞书身份（chat_bot / vod_bot 统一用扫码者 username 关联）
        if open_id and username:
            feishu_name = ""
            try:
                # 用新 bot 的通讯录读权限取扫码者飞书名（contact:user.base:readonly 已在 _ADDONS 申请；
                # 存量 bot 无权限则留空，由 p2p 确认/sync 兜底，见 feishu-app-scoped-openid-fix.md §2.4）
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
                # FR-18.7: 注册名语境——走 bind_feishu_identity 只写飞书三列，不碰平台列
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
    """扫码任务并发闸门（同步 DB 段）：由 async 路由经 `asyncio.to_thread` 调用，
    不在事件循环上做同步 SELECT/UPDATE。"""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        # created_at 为 SQLite datetime('now')（UTC 字符串），用带 -STALE_TTL 修饰的比较即可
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
                # stale = created_at < (now - STALE_TTL)
                # N1a 修复：原写法 `SELECT datetime('now', ?)` 是绑定参数变体，
                # 兼容层无法翻译（MySQL 1064 被 except 吞掉 → stale 恒 False，
                # 用户被 409 卡死）。改应用层预计算 cutoff——SQLite datetime('now')
                # 是 UTC "%Y-%m-%d %H:%M:%S" 字符串，Python 用 gmtime 生成同格式，
                # 双方言行为一致。
                _cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - STALE_TTL))
                stale = bool(old_created) and old_created < _cutoff
            except Exception:
                stale = False  # 解析失败保守不当 stale（避免误作废进行中任务）
            if not stale:
                raise HTTPException(status_code=409, detail={
                    "code": 409,
                    "message": "已有扫码配置正在进行，请稍候",
                    "task_id": old_task_id,  # 供前端确认重开（docs/weekly-08 方案）
                })
            # stale：自动作废旧任务（置 failed），让新任务得以启动
            _update_task(old_task_id, status=_STATUS_FAILED,
                         error="stale onboard expired (auto-closed)",
                         finished_at=datetime.now().isoformat())
            log.info(f"Feishu onboard start: auto-closed stale task {old_task_id} "
                     f"(created_at={old_created}, >STALE_TTL={STALE_TTL}s)")



def _guard_and_create_task(user_id, task_id, bot_type, repo_key) -> None:
    """并发闸门 + 任务落库，在**同一把** `db_lock` 内一次完成。

    分两次 `asyncio.to_thread` 调用会在两个 await 之间留出事件循环调度点：
    两个并发 /start 都能在闸门的 SELECT 里读到空结果、然后各自 INSERT，
    同进程的「查重→插入」原子性丢失（架构守护 N1）。`db_lock` 是 RLock，
    闸门与 `_create_task` 内部各自的 `with db_lock:` 可重入。
    """
    from src.kernel.session_manager import db_lock
    with db_lock:
        _guard_active_onboard(user_id)
        _create_task(task_id, bot_type, repo_key, user_id)


@router.post("/start", operation_id="feishu_onboard_start", summary="Start Feishu scan onboarding", description="Creates a scan-onboarding task and returns task_id; poll status for the QR/result.")
@audited
async def start_onboard(body: StartBody, user: dict = Depends(require_no_session_token)):
    """创建扫码任务，返回 task_id（前端轮询 status 获取二维码/结果）。"""
    if body.bot_type not in ("chat_bot", "vod_bot"):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "bot_type 仅支持 chat_bot / vod_bot"})
    if body.bot_type == "vod_bot" and not body.repo_key:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "vod_bot 需要 repo_key"})

    # 并发限制：同用户同时只允许一个进行中的扫码任务。
    # 2026-10-19（428）：
    # - 409 时 detail 附带旧 task_id，供前端「确认重开」直接作废旧任务（不再只能干等）。
    # - STALE_TTL 兜底：进行中任务超过存活时间（如进程重启丢协程/二维码过期未确认）自动置
    #   failed 并放行新任务，杜绝 waiting_confirm 永久滞留阻塞再扫码（docs/weekly-08 方案 §1.3）。
    # 同步 DB 段（并发闸门）下放线程池：本路由必须保持 async def —— 末尾要
    # `asyncio.create_task` 起扫码协程；同步 def 路由由 FastAPI 丢进线程池，
    # 线程内无事件循环 → create_task 抛 RuntimeError → 端点 500、DB 留 pending，
    # 用户 STALE_TTL(600s) 内无法再次扫码（架构守护 F2）。
    task_id = uuid.uuid4().hex
    # 闸门与 INSERT 合并为一次线程调用（架构守护 N1）：两次 to_thread 会在
    # 两个 await 之间留出调度点，两个并发 /start 能同时通过查重。
    await asyncio.to_thread(_guard_and_create_task, user["id"], task_id,
                            body.bot_type, body.repo_key)
    task = asyncio.create_task(_run_registration(task_id, body.bot_type, body.repo_key,
                                                 user["id"], user.get("username", "")))
    _TASKS[task_id] = task
    log.info(f"Feishu onboard start: task={task_id} bot_type={body.bot_type} user={user['id']}")
    return {"task_id": task_id, "status": _STATUS_PENDING}

@router.get("/status", operation_id="feishu_onboard_status", summary="Get Feishu onboarding status", description="Queries the scan-onboarding task status.")
def onboard_status(task_id: str = Query(...), user: dict = Depends(require_no_session_token)):
    """查询扫码任务状态（前端轮询）。"""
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
    """取消进行中的扫码任务。已 connected 的任务取消为幂等，不影响已保存配置。"""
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
