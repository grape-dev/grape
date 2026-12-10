"""Chat Agent 路由：对话、消息、配置、反馈"""

import json, asyncio, tempfile, os, threading, time

from src.kernel.config import WORKSPACE_DIR, CHAT_CWD_BASE, log

from src.kernel.prompt_builder import build_general_chat_prompt, resolve_task_server_env

def _get_acc(username: str):
    from src.domains.mgmt import public as _mgmt_acc
    return _mgmt_acc.grape_account_by_username(username)

from src.kernel.token_service import is_auth_401_error

def _get_chat_cwd(user_id: int, repo_key: str, conv_id: str) -> str:
    """每个 conversation 独立工作目录，避免相互影响。

    统一结构 WORKSPACE_DIR/{owner}/{repo}/chat/{uid}/{conv_id}，与飞书 IM 严格一致
    （同一 conv_id 同一路径，见 web-chat-no-response-cwd-fix.md §4）。
    远端 worker 执行时按 _remap_cwd 映射到各自用户 home；本机 direct 执行 root 可写。
    """
    from src.kernel.repo_key import workspace_repo_dir
    path = os.path.join(workspace_repo_dir(repo_key or ""),
                        "chat", str(user_id), conv_id)
    os.makedirs(path, exist_ok=True)
    return path

_CHAT_AGENT_SEMAPHORE = threading.Semaphore(20)

def _engine_aware_session_gate(cfg: dict, runtime_session_id: str) -> tuple:
    """会话续接引擎感知门（QA #1230 I-6：四处逐字复制的分支单点化）。

    ses_ 前缀是 opencode 会话形态门；aishell-dsh 后端（二期 resume）的 sessionId
    为 uuid 形态，保留原值供 session/resume 续聊；dsh 后端（capabilities.session_resume
    = false，session-<uuid> 仅存于创建主机）不续接外部会话 id，一律返回空由引擎每轮
    新建（Issue #6230）；其余后端维持原门（非 ses_ 清空，防错认 opencode 会话）。
    返回 (生效的 runtime_session_id, has_valid_session)。
    """
    from src.domains.runtime.engine.instances import canonical_engine
    _sid_engine = canonical_engine((cfg.get("backend") or "").strip().lower())
    if _sid_engine == "aishell-dsh":
        return runtime_session_id, bool(runtime_session_id)
    if _sid_engine == "dsh":
        return "", False
    if runtime_session_id and not runtime_session_id.startswith("ses_"):
        runtime_session_id = ""
    return runtime_session_id, bool(runtime_session_id.startswith("ses_"))

from fastapi import APIRouter, HTTPException, Depends, Query, Request

from fastapi.responses import StreamingResponse

from pydantic import BaseModel

from src.api.deps import get_current_user_or_api_key, require_no_session_token


from src.domains.mgmt import public as mgmt_public
from src.domains.runtime import public as _rt

from src.kernel.session_manager import (
    create_conversation, get_user_conversations, get_conversation,
    add_message, get_messages, touch_conversation, update_conversation,
    delete_messages_by_conv, delete_conversation,
    get_chat_config as _get_chat_config,
    set_chat_config as _set_chat_config,
    mark_task_processing_by_conversation,
    get_message, recall_message, recall_agent_replies_by_task, is_task_recalled,
)

router = APIRouter(prefix="/api/chat", tags=["chat"])

from src.domains.runtime.public import CHAT_ENGINE_UNAVAILABLE_REPLY  # noqa: E402

def _orphan_timeout_secs() -> float:
    raw = os.environ.get("GRAPE_CHAT_ORPHAN_TURN_TIMEOUT_SECS", "")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 30 * 60.0
    return value if value > 0 else 30 * 60.0


ORPHAN_TURN_TIMEOUT_SECS = 30 * 60.0


def _turn_age_secs(created_at: str) -> float | None:
    """DB 时间戳 → 距今秒数（解析失败/未来时间返回 None，调用方按"未知"处理）。"""
    try:
        from src.domains.runtime.engine.health import parse_dt
        import time as _t
        ts = parse_dt(str(created_at or ""))
        if ts is None:
            return None
        age = _t.time() - ts
        return age if age >= 0 else None
    except Exception:
        return None

class ChatMessage(BaseModel):
    message: str
    repo_key: str = ""
    conversation_id: str = ""
    image_data: str = ""
    video_data: str = ""
    file_data: str = ""
    plugins: list[str] | None = None

class FeedbackBody(BaseModel):
    seq: int
    feedback_type: str = "create_issue"
    comment: str = ""


def _normalize_plugins(raw) -> list[str]:
    """插件名数组去空/去重（Issue #5462）。"""
    out: list[str] = []
    for p in raw or []:
        if isinstance(p, str):
            name = p.strip()
            if name and name not in out:
                out.append(name)
    return out


def _resolve_effective_plugins(body_plugins, cfg: dict) -> list[str]:
    """本条实际生效插件：前端显式携带优先（含空数组），缺省回退会话默认（Issue #5462）。"""
    if body_plugins is None:
        return _normalize_plugins((cfg or {}).get("plugins") or [])
    return _normalize_plugins(body_plugins)


def _validate_plugins(plugins, repo_key: str = "") -> list[str]:
    """逐项存在性校验，返回缺失插件名（只告警不阻塞，Issue #5462）。"""
    if not plugins:
        return []
    try:
        from src.domains.runtime.engine.plugin_state import missing_plugin_names
        missing = missing_plugin_names(plugins)
    except Exception as _e:  # noqa: BLE001 - 校验自身异常按存在处理
        log.warning(f"Chat plugins validation unavailable: {_e}")
        return []
    if missing:
        log.warning(f"Chat submit: plugins not found (soft ref, not blocking): {missing} "
                    f"repo={repo_key}")
    return missing

@router.get("/analyze-image")
async def analyze_image(request: Request):
    """供 agent curl 调用：下载图片 → VLM 分析 → 返回文字描述。

    agent 在 issue body 里看到图片链接后，curl 调用本端点获取图片内容描述。
    VLM 管线三级降级：qwen2.5-vl-72b 真视觉 → OCR+LLM 猜图 → 纯 OCR。

    注意：用 Request 而非 url 参数，因为 OBS 签名 URL 含未编码的 &（AccessKeyId=…&Signature=…），
    FastAPI 的 query parameter 解析会按 & 截断，导致 url 只拿到第一个参数。
    从原始 query string 手动提取 url= 后的完整内容。
    """
    from urllib.parse import urlparse
    import tempfile, urllib.request

    raw_qs = request.url.query
    if raw_qs.startswith("url="):
        url = raw_qs[4:]
    else:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "missing url parameter"})

    parsed = urlparse(url)
    _allowed_hosts = set()
    try:
        from src.domains.runtime.vcs.platform_card import (
            list_vcs_platforms as _lvp, get_platform_card as _gpc)
        for _p in _lvp():
            _c = _gpc(_p)
            if _c is None:
                continue
            if getattr(_c, "host", ""):
                _allowed_hosts.add(_c.host)
            _ib = (getattr(_c, "user_images_base", "") or "").strip()
            if _ib:
                _h = urlparse(_ib).hostname
                if _h:
                    _allowed_hosts.add(_h)
    except Exception as _e:
        log.warning(f"analyze-image: platform card allowlist unavailable: {_e}")
    _host = (parsed.hostname or "").lower()
    _allowed_suffixes = (".myhuaweicloud.com",)
    if _host not in _allowed_hosts and not any(
            _host == h or _host.endswith("." + h) for h in _allowed_hosts) \
            and not any(_host.endswith(s) for s in _allowed_suffixes):
        return {"error": "domain not allowed", "url": url}

    tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    try:
        urllib.request.urlretrieve(url, tmp.name)
    except Exception as e:
        os.unlink(tmp.name)
        return {"error": f"download failed: {e}", "url": url}

    try:
        import importlib.util as _ilu
        _spec = _ilu.spec_from_file_location("image_understanding",
            os.path.join(os.path.dirname(__file__), "..", "agents", "image_understanding.py"))
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        desc = _mod.understand_image(tmp.name)
    except Exception as e:
        log.warning(f"analyze-image: understanding failed: {e}")
        desc = ""
    finally:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass

    return {"url": url, "description": desc or "(无法分析图片内容)"}

@router.get("/image/{conv_id}/{filename}")
def serve_chat_image(conv_id: str, filename: str, thumb: str = Query(default="")):
    """Serve chat image file. No auth — images are referenced by unguessable timestamp filenames.

    When thumb=1 is passed, serves a dynamically compressed thumbnail (max 300px, JPEG q75).
    """
    import os as _os
    from fastapi.responses import FileResponse, Response
    _grape_root = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))))
    import re as _re
    if not _re.match(r'^[a-zA-Z0-9_\-]+$', conv_id) or not _re.match(r'^[a-zA-Z0-9_\-]+\.(png|jpg|jpeg)$', filename):
        raise HTTPException(status_code=400, detail="Invalid path")
    fpath = _os.path.join(_grape_root, "data", "chat_images", conv_id, filename)
    if not _os.path.isfile(fpath):
        raise HTTPException(status_code=404, detail="Image not found")

    if thumb == "1":
        try:
            from PIL import Image as _PILImg
            import io as _io
            pil_img = _PILImg.open(fpath)
            if pil_img.mode != "RGB":
                pil_img = pil_img.convert("RGB")
            max_dim = 300
            w, h = pil_img.size
            if max(w, h) > max_dim:
                scale = max_dim / max(w, h)
                pil_img = pil_img.resize((int(w * scale), int(h * scale)), getattr(_PILImg, 'Resampling', _PILImg).LANCZOS)
            buf = _io.BytesIO()
            pil_img.save(buf, format="JPEG", quality=75, optimize=True)
            return Response(content=buf.getvalue(), media_type="image/jpeg",
                            headers={"Cache-Control": "public, max-age=86400"})
        except Exception:
            pass

    _mt = "image/jpeg" if fpath.lower().endswith((".jpg", ".jpeg")) else "image/png"
    return FileResponse(fpath, media_type=_mt, headers={"Cache-Control": "public, max-age=86400"})

@router.get("/conversations", operation_id="chat_conversations", summary="List conversations", description="Lists conversations (optionally filtered by repo_key).")
def list_conversations(repo_key: str = Query(default=""), user: dict = Depends(require_no_session_token)):
    convs = get_user_conversations(user["id"], repo_key=repo_key)
    return {"conversations": convs}

class NewConversationBody(BaseModel):
    repo_key: str = ""

@router.post("/conversations", operation_id="chat_conversations_create", summary="Create conversation", description="Creates a new chat conversation for a repo_key.")
def new_conversation(body: NewConversationBody, user: dict = Depends(require_no_session_token)):
    cid = create_conversation(user["id"], repo_key=body.repo_key)
    return {"conversation_id": cid}

@router.delete("/conversations/{conv_id}", operation_id="chat_conversations_delete", summary="Delete conversation", description="Deletes a conversation and its messages.")
def remove_conversation(conv_id: str, user: dict = Depends(require_no_session_token)):
    conv = get_conversation(conv_id)
    if not conv or str(conv["user_id"]) != str(user["id"]):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "对话未找到"})
    delete_messages_by_conv(conv_id)
    delete_conversation(conv_id)
    return {"message": "对话已删除"}

class EnsureIssueConvBody(BaseModel):
    repo_key: str
    issue_number: int

@router.post("/conversations/ensure-issue", operation_id="chat_conversations_ensure_issue", summary="Ensure issue conversation", description="Finds or creates an Issue-scoped conversation by repo_key + issue_number (used by task-center jump). Rebuilds a deleted 'Issue #N' conversation with task context.")
def ensure_issue_conversation(body: EnsureIssueConvBody, user: dict = Depends(require_no_session_token)):
    """基于 repo_key + issue_number 查找或新建任务会话（Task Center 跳转用）。

    会话被删除后，Task Center 双击跳转时调用此接口重建「Issue #N」会话，
    并写入任务上下文消息 + 从 GitCode Issue 补拉 agent 评论。
    """
    from src.api.issues_center import _ensure_task_conversation, _get_issue_title
    from src.kernel.repo_key import to_repo_key
    rk = to_repo_key(body.repo_key)
    title = ""
    try:
        title = _get_issue_title(rk, body.issue_number)
    except Exception:
        pass
    conv_id = _ensure_task_conversation(user["id"], rk, body.issue_number, title=title)
    if not conv_id:
        raise HTTPException(status_code=500, detail={"code": 500, "message": "创建会话失败"})
    try:
        from src.kernel.session_manager import db as _db, db_lock as _dl
        with _dl:
            c = _db.cursor()
            c.execute("UPDATE issue SET conversation_id=? WHERE repo_key=? AND issue_number=?",
                      (conv_id, rk, body.issue_number))
            _db.commit()
    except Exception:
        pass
    try:
        from src.domains.runtime.pipeline.event_pipeline import _sync_issue_comments_to_conversation
        from src.kernel.repo_key import from_repo_key
        from src.kernel.repo import Repo
        _repo = from_repo_key(rk)
        _token = Repo(rk).bot_token
        if _repo and _token:
            _sync_issue_comments_to_conversation(rk, body.issue_number, _token, repository=_repo)
    except Exception:
        pass
    return {"conversation_id": conv_id}

@router.get("/messages/{conv_id}", operation_id="chat_messages", summary="List conversation messages", description="Lists messages of a conversation (limit/before pagination).")
def list_messages(conv_id: str, before: int = Query(0, ge=0), user: dict = Depends(require_no_session_token)):
    conv = get_conversation(conv_id)
    if not conv or str(conv["user_id"]) != str(user["id"]):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "对话未找到"})
    if not before and conv.get("conv_type") == "task" and conv.get("issue_number"):
        try:
            from src.domains.runtime.pipeline.event_pipeline import _sync_issue_comments_to_conversation
            from src.kernel.repo_key import from_repo_key
            from src.kernel.repo import Repo
            _rk = conv.get("repo_key", "")
            _repo = from_repo_key(_rk) if _rk else ""
            _token = Repo(_rk).bot_token if _rk else ""
            if _repo and _token:
                _sync_issue_comments_to_conversation(_rk, conv["issue_number"], _token, repository=_repo)
        except Exception:
            pass
    msgs = get_messages(conv_id, before_id=before)
    return {"messages": msgs, "conversation": conv}

_CHAT_ENQUEUE_MAP: dict[str, str] = {}

@router.post("/messages/{msg_id}/recall", operation_id="chat_recall_message", summary="Recall a message", description="Soft-deletes own user message and terminates the agent execution it triggered (reuses #136 stop mechanism). The original text is kept for re-editing.")
async def recall_chat_message(msg_id: int, user: dict = Depends(require_no_session_token)):
    """撤回本人已发送消息（Issue #442）。

    - 仅限本人会话内的 user 消息（他人消息/agent 消息拒绝）
    - 软删除（deleted=1，保留原文供「重新编辑」），同轮 agent 回复一并软删除
    - 先置撤回状态，再终止该轮执行：
      - direct 模式：ChatTaskManager.cancel（cancelled 后丢弃后续状态推送）
      - remote 模式：service.cancel_task(enqueue_tid)（复用 #136，worker 心跳感知杀引擎）
    - 幂等：已撤回消息重复调用返回 200 {recalled: true}
    """
    from src.api.chat_task_manager import ChatTaskManager

    msg = get_message(msg_id)
    if not msg:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "消息不存在"})
    conv = get_conversation(msg["conversation_id"])
    if not conv or str(conv["user_id"]) != str(user["id"]):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "消息不存在"})
    if msg["role"] != "user":
        raise HTTPException(status_code=400, detail={"code": 400, "message": "仅支持撤回自己发送的消息"})
    if msg.get("deleted"):
        task_id = msg.get("task_id") or ""
        return {"recalled": True, "message_id": msg_id, "task_id": task_id, "terminated": False}

    task_id = msg.get("task_id") or ""
    recall_message(msg_id)
    recall_agent_replies_by_task(task_id)
    terminated = ChatTaskManager.cancel(task_id, reason="用户撤回消息，终止执行")
    enqueue_tid = _CHAT_ENQUEUE_MAP.get(task_id, "")
    if not enqueue_tid and task_id and not str(task_id).startswith("chat_"):
        enqueue_tid = task_id
    if enqueue_tid:
        try:
            from src.domains.runtime.engine.service import cancel_task as _svc_cancel_task
            _svc_cancel_task(enqueue_tid)
            terminated = True
        except Exception as e:
            log.warning(f"[Chat recall] cancel remote task failed: enqueue_tid={enqueue_tid} err={e}")
    elif task_id:
        log.info(f"[Chat recall] cross-master recall: local map miss task_id={task_id}; "
                 f"the owning master's loop will cancel the enqueued task")
    log.info(f"[Chat recall] msg={msg_id} conv={msg['conversation_id']} task={task_id} "
             f"terminated={terminated} user={user['username']}")
    return {"recalled": True, "message_id": msg_id, "task_id": task_id, "terminated": terminated}

def _auto_title(conv: dict, message: str):
    """首次消息时自动生成对话标题"""
    if conv and not conv.get("title") and message:
        title = message.strip()[:30]
        if len(message) > 30:
            title += "..."
        update_conversation(conv["id"], title=title)

def _dispatch_push_to_main_loop(coro):
    """把 web→飞书推送协程投递到主事件循环执行（引擎侧 egress 共享 session 同 loop）。

    返回主 loop 的 Future（调用方不等待——fire-and-forget），失败仅告警；
    拿不到主 loop（启动异常/测试）→ 兜底 asyncio.run 现跑。
    """
    import asyncio
    loop = _CHAT_MAIN_LOOP
    if loop is not None and loop.is_running():
        try:
            fut = asyncio.run_coroutine_threadsafe(coro, loop)
            fut.add_done_callback(lambda f: f.exception() if not f.cancelled() and f.exception() else None)
            return fut
        except Exception as e:
            log.warning(f"Chat web->feishu push dispatch failed: {e}")
    try:
        asyncio.run(coro)
    except Exception as e:
        log.warning(f"Chat web->feishu push (fallback) failed: {e}")
    return None

async def _push_reply_to_feishu(conv: dict | None, user: dict, text: str):
    """web 答复推送到飞书（feishu-web-chat-unified-design.md §3.2）。

    conversation 已被飞书接入（im_channel_id 非空）时，用该用户当前 **活跃的飞书安装**
    （读 grape_t_channel_installation，旧 IM 下线 A2 M2 后不再经 BotManager）主动推送答复。

    说明：每次推送按 app_id 复用一份 FeishuAsync（同一主事件循环内使用）。
    """
    try:
        im_channel_id = (conv or {}).get("im_channel_id", "")
        if not im_channel_id:
            return
        from src.api.issues_center import _get_feishu_open_id
        _repo_key = (conv or {}).get("repo_key", "")
        open_id = _get_feishu_open_id(user.get("username", ""), _repo_key)
        if not open_id and im_channel_id.startswith("ou_"):
            open_id = im_channel_id
        if not open_id:
            return
        from src.domains.runtime.im.engine_wiring import get_active_installation
        inst = get_active_installation("user", owner_user_id=str(user.get("id") or ""),
                                       channel_type="feishu")
        if not inst:
            return
        cfg = inst.get("config") or {}
        app_id, app_secret = str(cfg.get("app_id", "")), str(cfg.get("app_secret", ""))
        if not app_id or not app_secret:
            return
        from src.domains.runtime.im.engine_wiring import feishu_api
        from src.domains.runtime.im.feishu_async import BotContext
        api = feishu_api(app_id)
        ctx = _feishu_push_ctx(app_id, app_secret)
        await api.send_card_to_user(ctx, open_id, f"[来自Web] {text[:1800]}", title="Chat Agent")
        log.info(f"Chat web->feishu push: conv={(conv or {}).get('id')} "
                 f"open_id={open_id[:20]} text_len={len(text)}")
    except Exception as e:
        log.warning(f"Chat web->feishu push failed: {e}")

def _resolve_gitcode_token(user_token: str, repo_key: str = "") -> str:
    """Resolve GitCode token for agent injection (Issue #344: no session cache).

    R18.6.14: 改为调 TokenResolver.resolve()，统一走策略链。
    - 有 user_token 时直接用（Chat 场景传入的当前用户 token）
    - 无 user_token 时调 resolve_repo_token() 走 TokenResolver 策略链获取
    R20.8.4: token 过期时不重试（TokenResolver 短路返回空串，agent 不注入 token）。
    """
    if user_token:
        return user_token
    if repo_key:
        try:
            from src.kernel.token_service import resolve_repo_token
            _result = resolve_repo_token(repo_key)
            if _result.token:
                return _result.token
            from src.kernel.token_service import detect_and_mark_repo_token_expired
            _error_code = detect_and_mark_repo_token_expired(repo_key)
            if _error_code:
                log.warning(f"Chat resolve token: token expired (error_code={_error_code}), repo={repo_key}")
        except Exception as e:
            log.warning(f"Chat resolve token failed: {e}")
    return ""

def _build_web_user_info(user: dict, acc: dict | None = None) -> str:
    """构建 Web Chat prompt 的用户基本信息（与飞书 user_info 格式一致）。

    user 为 FastAPI 当前用户 dict；acc 为 grape_accounts 行（含 nickname）。
    注入后使 Web Agent 感知说话者身份（chat-prompt-overview.md §2.1，补 Web Chat
    无 user_info 缺口）。

    P1 收口：平台登录名按身份域（external_identities）逐条注入，平台名取平台卡目录
    ——不再写死 `GitCode login:`（华为等纯登录渠道没有 grape 侧 VCS login，写死会
    给 agent 一个不存在的身份）。无平台绑定时只注入中性的 grape 账号名。
    """
    try:
        username = (user.get("username") or "").strip()
        if not username:
            return ""
        lines = ["## 用户基本信息"]
        lines.append(f"  Grape 账号：{username}")
        try:
            from src.domains.mgmt.public import list_platform_links
            from src.domains.runtime.vcs.platform_card import (
                list_vcs_platforms as _lvp, display_name_for_repo_key as _dname)
            _idents = [i for i in (list_platform_links(str(user.get("id") or "")) or [])
                       if (i.get("external_login") or "").strip()]
            _order = {p: n for n, p in enumerate(_lvp())}
            _idents.sort(key=lambda i: _order.get(i.get("provider") or "", len(_order)))
            for _i in _idents:
                _p = _i.get("provider") or ""
                lines.append(f"  {_dname(f'{_p}:x/x')} 登录名：{_i['external_login']}")
        except Exception as _e:
            log.warning(f"_build_web_user_info: platform identities unavailable: {_e}")
        nickname = (acc or {}).get("nickname") or ""
        if nickname and nickname != username:
            lines.append(f"  昵称：{nickname}")
        return "\n".join(lines)
    except Exception:
        return ""

def _build_chat_prompt_for(cfg: dict, user: dict, acc: dict | None, history: list,
                           repo_key: str, conv: dict | None, message: str,
                           skill_name: str = "", skill_id: int = 0, *,
                           backend_name: str = "", runtime_id=None,
                           has_valid_session=None, plugins=None):
    """Chat prompt 统一构建入口（Issue #2546：build_general_chat_prompt 五处复制粘贴收敛）。

    task 会话（conv.conv_type=='task'）→ build_issue_chat_prompt；一般会话 →
    build_general_chat_prompt（全仓唯一直接调用点）。后续 prompt 新增参数（如
    runtime_id / installing_plugins）只改本函数即可覆盖全部 chat 端点，杜绝
    「改一处漏三处」。

    语义差异点显式参数化，不隐藏分支：
    - backend_name：send/stream/submit/async 注入引擎名；_enqueue_chat 原路径
      不注入，显式传空串。
    - runtime_id：task 分支注入用；默认取 cfg.runtime_id；_enqueue_chat 传其
      已解析的本机/远端 id。
    - has_valid_session：默认（None）按 conv.runtime_session_id 经
      _engine_aware_session_gate 计算（send/stream/submit/async 共用语义）；
      _enqueue_chat 的会话态来自 agent session store，由调用方算好显式传入。

    返回 (prompt, runtime_session_id)：runtime_session_id 为引擎感知门生效后的
    conv 会话 id，send/stream/submit/async 端点直接消费该返回值下传引擎（不再各自
    用 startswith("ses_") 重新派生，Issue #6230）；has_valid_session 显式传入时为
    None——调用方自持会话态。
    """
    if has_valid_session is None:
        runtime_session_id = conv.get("runtime_session_id", "") if conv else ""
        runtime_session_id, has_valid_session = _engine_aware_session_gate(cfg, runtime_session_id)
    else:
        runtime_session_id = None
    if runtime_id is None:
        runtime_id = cfg.get("runtime_id", 0)
    account = user.get("username") or ""
    if conv and conv.get("conv_type") == "task":
        from src.kernel.prompt_builder import build_issue_chat_prompt
        prompt = build_issue_chat_prompt(message, repo_key, history, conv,
                                         account=account, runtime_id=runtime_id,
                                         has_valid_session=has_valid_session,
                                         plugins=plugins,
                                         user_id=str(user.get("id") or ""))
    else:
        prompt = build_general_chat_prompt(message, repo_key, history, skill_name, skill_id,
                                           runtime_id=runtime_id,
                                           backend_name=backend_name,
                                           user_info=_build_web_user_info(user, acc),
                                           has_valid_session=has_valid_session,
                                           plugins=plugins,
                                           user_id=str(user.get("id") or ""))
    return prompt, runtime_session_id

def _save_chat_images(image_data: str, conv_id: str) -> list:
    """Save image(s) from base64 data to filesystem, return list of URL paths."""
    if not image_data:
        return []
    try:
        import base64 as _b64, os as _os, time as _time
        s = image_data.strip()
        if s.startswith("["):
            images = json.loads(s)
        else:
            images = [s]
        _grape_root = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))))
        img_dir = _os.path.join(_grape_root, "data", "chat_images", conv_id)
        _os.makedirs(img_dir, exist_ok=True)
        urls = []
        for i, b64 in enumerate(images):
            if not b64:
                continue
            raw = b64
            if raw.startswith("data:"):
                raw = raw.split(",", 1)[-1]
            try:
                img_bytes = _b64.b64decode(raw)
            except Exception:
                continue
            try:
                from PIL import Image as _PILImg
                import io as _io
                pil_img = _PILImg.open(_io.BytesIO(img_bytes))
                if pil_img.mode in ("RGBA", "LA", "P"):
                    pil_img = pil_img.convert("RGB")
                elif pil_img.mode != "RGB":
                    pil_img = pil_img.convert("RGB")
                max_dim = 800
                w, h = pil_img.size
                if max(w, h) > max_dim:
                    scale = max_dim / max(w, h)
                    pil_img = pil_img.resize((int(w * scale), int(h * scale)), getattr(_PILImg, 'Resampling', _PILImg).LANCZOS)
                buf = _io.BytesIO()
                pil_img.save(buf, format="JPEG", quality=85, optimize=True)
                img_bytes = buf.getvalue()
            except Exception as e:
                log.warning(f"Chat: image compress failed, using raw: {e}")
            ts = int(_time.time() * 1000)
            fname = f"{ts}_{i}.jpg"
            fpath = _os.path.join(img_dir, fname)
            with open(fpath, "wb") as f:
                f.write(img_bytes)
            urls.append(f"/api/chat/image/{conv_id}/{fname}")
            log.info(f"Chat: saved image {fpath} ({len(img_bytes)} bytes)")
        return urls
    except Exception as e:
        log.warning(f"Chat: save images failed: {e}")
        return []

def _build_image_markers(urls: list) -> str:
    """Build [chat_img:url] markers for message content."""
    if not urls:
        return ""
    return "\n" + "\n".join(f"[chat_img:{u}]" for u in urls)

def _understand_image(image_data: str) -> str:
    """Analyze image(s) from base64 data and return description for prompt injection.

    Supports: JSON array of base64 strings (multi-image), or single base64 string.
    """
    if not image_data:
        return ""

    try:
        import importlib.util as _ilu
        import os as _os
        _spec = _ilu.spec_from_file_location("image_understanding",
            _os.path.join(_os.path.dirname(__file__), "..", "agents", "image_understanding.py"))
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)

        images = []
        s = image_data.strip()
        if s.startswith("["):
            images = json.loads(s)
        else:
            images = [s]

        parts = []
        for i, b64 in enumerate(images):
            if not b64:
                continue
            desc = _mod.understand_image_from_base64(b64)
            if desc:
                if len(images) > 1:
                    parts.append(f"### 图片 {i+1}\n{desc}")
                else:
                    parts.append(desc)
            else:
                if len(images) > 1:
                    parts.append(f"### 图片 {i+1}\n用户上传了一张图片，但未能提取有效信息。")
                else:
                    parts.append("用户上传了一张图片，但未能提取有效信息。")

        if not parts:
            return ""
        result = "\n\n".join(parts)
        if len(images) > 1:
            result = f"## 用户上传了 {len(images)} 张图片\n\n{result}\n\n## 请基于以上图片信息回答用户问题"
        else:
            result = result + "\n\n## 请基于以上图片信息回答用户问题"
        log.info(f"Web Chat: {len(images)} image(s) understood, {len(result)} chars total")
        return result
    except Exception as e:
        log.warning(f"Web Chat: image understanding failed: {e}")
        return f"用户上传了图片，但分析出错: {e}"

def _understand_video(video_data: str) -> str:
    """Analyze video from base64 data and return description for prompt injection."""
    if not video_data:
        return ""
    try:
        import importlib.util as _ilu
        import os as _os
        _spec = _ilu.spec_from_file_location("image_understanding",
            _os.path.join(_os.path.dirname(__file__), "..", "agents", "image_understanding.py"))
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)

        raw = video_data
        if raw.startswith("data:"):
            raw = raw.split(",", 1)[-1]
        import base64 as _b64
        desc = _mod.understand_video_from_bytes(_b64.b64decode(raw))
        if desc:
            log.info(f"Web Chat: video understood, {len(desc)} chars")
            return desc
        return "用户上传了一个视频，但未能提取有效信息。"
    except Exception as e:
        log.warning(f"Web Chat: video understanding failed: {e}")
        return f"用户上传了视频，但分析出错: {e}"


from src.domains.runtime.routes import chat_files as _chat_files_mod
from src.domains.runtime.routes.chat_files import (  # noqa: E402
    CHAT_FILE_MAX_BYTES, CHAT_FILE_MAX_COUNT,
    _build_file_markers, _parse_chat_file_items, _save_chat_files,
    _understand_files, serve_chat_file, chat_file_key, get_chat_file_storage,
)
router.include_router(_chat_files_mod.router)

from src.api.chat_session_env import chat_session_env_extra, chat_repo_env

@router.post("/send", operation_id="chat_send", summary="Send message", description="Sends a chat message and returns the full assistant reply (text/structured).")
async def send_message(body: ChatMessage, user: dict = Depends(require_no_session_token)):
    conv_id = body.conversation_id
    if conv_id:
        conv = get_conversation(conv_id)
        if not conv or str(conv["user_id"]) != str(user["id"]):
            raise HTTPException(status_code=404, detail={"code": 404, "message": "对话不存在"})
    else:
        conv_id = create_conversation(user["id"], body.repo_key)
        conv = get_conversation(conv_id)

    add_message(conv_id, "user", body.message + _build_image_markers(_save_chat_images(body.image_data, conv_id)) + _build_file_markers(_save_chat_files(body.file_data, conv_id)))

    _msg_stripped = body.message.strip()
    if conv_id and conv and conv.get("conv_type") == "task" and conv.get("issue_number"):
        _task_issue_num = conv["issue_number"]
        _task_repo_key = conv.get("repo_key", "")
        import logging as _log_mod
        _chat_log = _log_mod.getLogger("devops-bot")
        if _msg_stripped in ["任务完成", "完成任务", "/done", "确认完成"]:
            try:
                from src.api.issues_center import confirm_issue_done
                confirm_issue_done(_task_repo_key, _task_issue_num, confirmed_by="chat_agent")
                add_message(conv_id, "assistant", "✅ 任务已确认完成")
                return {"conversation_id": conv_id, "reply": "✅ 任务已确认完成", "task_command": "done"}
            except Exception as _e:
                _chat_log.warning(f"Chat command confirm_done failed: {_e}")
        elif _msg_stripped in ["取消任务", "/cancel"]:
            try:
                from src.api.issues_center import cancel_issue_task
                cancel_issue_task(_task_repo_key, _task_issue_num)
                add_message(conv_id, "assistant", "任务已取消")
                return {"conversation_id": conv_id, "reply": "任务已取消", "task_command": "cancel"}
            except Exception as _e:
                _chat_log.warning(f"Chat command cancel failed: {_e}")
        elif _msg_stripped in ["恢复任务", "/resume"]:
            try:
                from src.api.issues_center import resume_issue_task
                resume_issue_task(_task_repo_key, _task_issue_num)
                add_message(conv_id, "assistant", "任务已恢复")
                return {"conversation_id": conv_id, "reply": "任务已恢复", "task_command": "resume"}
            except Exception as _e:
                _chat_log.warning(f"Chat command resume failed: {_e}")

    mark_task_processing_by_conversation(conv_id)

    cfg = _get_chat_config(user["id"])
    backend_name = cfg.get("backend", "")
    skill_name = cfg.get("skill", "") or "chat"
    skill_id = cfg.get("skill_id", 0) or 0
    acc = _get_acc(user["username"]) or {}
    history = get_messages(conv_id, limit=20) if body.conversation_id else []
    repo_key = conv.get("repo_key", "") if conv else body.repo_key
    from src.api.deps import get_user_token_for_repo
    user_token = get_user_token_for_repo(repo_key, user["username"], user_id=user["id"])
    gitcode_token = _resolve_gitcode_token(user_token, repo_key)
    _plugins = _resolve_effective_plugins(body.plugins, cfg)
    _validate_plugins(_plugins, repo_key)
    prompt, runtime_session_id = _build_chat_prompt_for(cfg, user, acc, history, repo_key, conv, body.message,
                                                        skill_name, skill_id, backend_name=backend_name,
                                                        plugins=_plugins)

    from src.kernel.config import log
    log.info(f"Chat send: backend={backend_name or '(none)'}, skill={skill_name}, has_token={bool(gitcode_token)}, user_msg={body.message[:100]}")

    if not gitcode_token and repo_key:
        _is_task_conv = conv and conv.get("conv_type") == "task"
        if _is_task_conv:
            _warn = "⚠️ Token 已过期或未配置，请在设置页重新绑定 Token 后重试"
            add_message(conv_id, "agent", _warn)
            return {"reply": _warn, "conversation_id": conv_id, "error_code": "TOKEN_EXPIRED"}
        else:
            log.warning(f"Chat send: no token for repo={repo_key}, but non-task conv — agent will start without VCS token")

    if body.image_data:
        prompt += "\n\n" + _understand_image(body.image_data)

    if body.file_data:
        prompt += "\n\n" + _understand_files(body.file_data)

    if body.video_data:
        prompt += "\n\n" + _understand_video(body.video_data)

    if not backend_name:
        _warn = CHAT_ENGINE_UNAVAILABLE_REPLY
        add_message(conv_id, "agent", _warn)
        await _push_reply_to_feishu(conv, user, _warn)
        return {"reply": CHAT_ENGINE_UNAVAILABLE_REPLY, "conversation_id": conv_id}

    from src.domains.runtime.engine.service import runtime_execution_kind, EXEC_MODE_DIRECT
    _rid = int(cfg.get("runtime_id") or 0)
    kind = runtime_execution_kind(_rid)
    if kind != EXEC_MODE_DIRECT:
        return _enqueue_chat(user, conv_id, body.message, repo_key, skill_name, skill_id, gitcode_token, body.image_data, body.video_data, _plugins, body.file_data)

    from src.domains.runtime.engine.executor import stream_chat_agent
    loop = asyncio.get_event_loop()
    collected = []
    new_runtime_session_id = ""
    _send_error = ""

    def run_agent():
        nonlocal new_runtime_session_id, _send_error
        from src.domains.insight.public import master_run, new_run_id
        _mu = master_run("chat", new_run_id("chat"), engine=backend_name,
                        cwd=_get_chat_cwd(user["id"], repo_key, conv_id),
                        session_id=runtime_session_id,
                        attr={"repo_key": repo_key, "scene_id": conv_id,
                              "agent_type": "chat", "user_id": user["id"],
                              "engine_id": _rid})
        _mu.start()
        try:
            with _CHAT_AGENT_SEMAPHORE:
                for evt_type, data in stream_chat_agent(
                    prompt=prompt, cwd=_get_chat_cwd(user["id"], repo_key, conv_id), session_id=runtime_session_id,
                    backend_name=backend_name, user_id=user["id"],
                    account=user["username"], user_token=gitcode_token, agent_name="Chat Agent",
                    agent_label=f"[Agent:chat|user:{user['username']}]",
                    repo_key=repo_key,
                    env_extra=chat_session_env_extra(
                        user["id"], conv_id, repo_key, runtime_id=_rid,
                        issue_number=(conv or {}).get("issue_number") or ""),
                ):
                    _mu.feed(evt_type, data)
                    if evt_type == "step_start":
                        log.info(f"  ▶ {data}")
                    elif evt_type == "text":
                        log.info(f"  💬 {data[:120]}")
                    elif evt_type == "reasoning":
                        log.info(f"  🤔 {data[:120]}")
                    elif evt_type == "tool_use":
                        log.info(f"  🔧 {str(data)[:150]}")
                    elif evt_type == "step_finish":
                        log.info(f"  ✅ {data}")
                    elif evt_type == "done":
                        log.info(f"  ✅ Done: exit={data.get('exit_code')}, text_len={len(data.get('text',''))}")
                        if isinstance(data, dict):
                            _done_errs = data.get("errors") or []
                            _done_stderr = data.get("stderr") or ""
                            if _done_errs:
                                _send_error = " ".join(str(e) for e in _done_errs) + " " + str(_done_stderr)
                            elif _done_stderr:
                                _send_error = str(_done_stderr)

                    if evt_type == "text":
                        text = data.get("text", "") if isinstance(data, dict) else str(data)
                        if text:
                            collected.append(text)
                    elif evt_type == "done":
                        if isinstance(data, dict):
                            nsid = data.get("oc_session_id", "")
                            if nsid:
                                new_runtime_session_id = nsid
                            if not collected:
                                done_text = data.get("text", "")
                                if done_text:
                                    collected.append(done_text)
                    elif evt_type in ("error"):
                        _send_error = str(data)[:500]
                        break
        finally:
            _mu.finish(session_id=new_runtime_session_id)
        return "".join(collected)

    reply = await loop.run_in_executor(None, run_agent)
    if not reply:
        reply = f"收到您的消息：「{body.message}」\n\n当前使用 {backend_name} 后端处理。"

    _error_code = ""
    if repo_key and _send_error:
        _err_lower = _send_error.lower()
        _is_401 = is_auth_401_error(_err_lower)
        if _is_401:
            try:
                from src.kernel.token_service import detect_and_mark_repo_token_expired
                _error_code = detect_and_mark_repo_token_expired(repo_key) or ""
            except Exception as _e:
                log.warning(f"Chat post-exec 401 detect failed: {_e}")
            if _error_code:
                from src.domains.runtime.vcs.platform_card import display_name_for_repo_key
                _pName = display_name_for_repo_key(repo_key)
                reply = f"⚠️ {_pName} Token 已过期或被撤销，请在设置页重新绑定 Token 后重试。"

    add_message(conv_id, "agent", reply, plugins=_plugins)
    touch_conversation(conv_id)
    await _push_reply_to_feishu(conv, user, reply)
    if new_runtime_session_id:
        update_conversation(conv_id, runtime_session_id=new_runtime_session_id)
    _result = {"reply": reply, "conversation_id": conv_id}
    if _error_code:
        _result["error_code"] = _error_code
    return _result

@router.post("/send/stream", operation_id="chat_send_stream", summary="Send message (SSE stream)", description="Sends a chat message over SSE: data:{delta} ... then data:{done}.")
async def send_message_stream(body: ChatMessage, user: dict = Depends(require_no_session_token)):
    conv_id = body.conversation_id
    if conv_id:
        conv = get_conversation(conv_id)
        if not conv or str(conv["user_id"]) != str(user["id"]):
            raise HTTPException(status_code=404, detail={"code": 404, "message": "对话不存在"})
    else:
        conv_id = create_conversation(user["id"], body.repo_key)
    conv = get_conversation(conv_id)
    _auto_title(conv, body.message)

    import uuid as _uuid
    chat_task_id = "chat_" + _uuid.uuid4().hex[:12]
    add_message(conv_id, "user", body.message + _build_image_markers(_save_chat_images(body.image_data, conv_id)) + _build_file_markers(_save_chat_files(body.file_data, conv_id)), task_id=chat_task_id, generate_status=1)
    mark_task_processing_by_conversation(conv_id)

    cfg = _get_chat_config(user["id"])
    backend_name = cfg.get("backend", "")
    skill_name = cfg.get("skill", "") or "chat"
    skill_id = cfg.get("skill_id", 0) or 0
    acc = _get_acc(user["username"]) or {}
    history = get_messages(conv_id, limit=20)
    repo_key = conv.get("repo_key", "") if conv else body.repo_key
    from src.api.deps import get_user_token_for_repo
    user_token = get_user_token_for_repo(repo_key, user["username"], user_id=user["id"])
    gitcode_token = _resolve_gitcode_token(user_token, repo_key)
    _plugins = _resolve_effective_plugins(body.plugins, cfg)
    _validate_plugins(_plugins, repo_key)
    prompt, runtime_session_id = _build_chat_prompt_for(cfg, user, acc, history, repo_key, conv, body.message,
                                                        skill_name, skill_id, backend_name=backend_name,
                                                        plugins=_plugins)

    from src.kernel.config import log
    log.info(f"Chat send/stream: backend={backend_name or '(none)'}, skill={skill_name}, has_token={bool(gitcode_token)}, user_msg={body.message[:100]}")

    if body.image_data:
        prompt += "\n\n" + _understand_image(body.image_data)

    if body.file_data:
        prompt += "\n\n" + _understand_files(body.file_data)

    if body.video_data:
        prompt += "\n\n" + _understand_video(body.video_data)

    if not backend_name:
        _reply = CHAT_ENGINE_UNAVAILABLE_REPLY
        add_message(conv_id, "agent", _reply, plugins=_plugins)
        await _push_reply_to_feishu(conv, user, _reply)
        return StreamingResponse(
            iter([f"data: {json.dumps({'type': 'done', 'text': _reply, 'conversation_id': conv_id})}\n\n"]),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    from src.domains.runtime.engine.service import runtime_execution_kind, EXEC_MODE_DIRECT
    rid = cfg.get("runtime_id") or 0
    if not rid:
        try:
            from src.domains.runtime.engine.engine_select import resolve_chat_engine
            rid = resolve_chat_engine(user.get("id") or 0, user.get("username") or "",
                                       repo_key, "chat") or 0
        except Exception:
            rid = 0
    kind = runtime_execution_kind(rid)
    from src.domains.runtime.engine.service import runtime_credential_id
    if (runtime_credential_id(rid) or 0) == 0:
        kind = EXEC_MODE_DIRECT
    if kind != EXEC_MODE_DIRECT:
        from src.domains.runtime.engine.service import runtime_credential_id
        if (runtime_credential_id(rid) or 0) == 0 and backend_name:
            from src.kernel.session_manager import _resolve_chat_runtime_id
            _rid2 = _resolve_chat_runtime_id(backend_name) or 0
            if _rid2:
                rid = _rid2
                kind = runtime_execution_kind(rid)
        if kind != EXEC_MODE_DIRECT:
            from src.domains.runtime.engine.service import _remote_runtime_ready
            if not _remote_runtime_ready(rid) and backend_name:
                from src.kernel.session_manager import _resolve_chat_runtime_id
                _rid3 = _resolve_chat_runtime_id(backend_name) or 0
                if _rid3 and _remote_runtime_ready(_rid3):
                    rid = _rid3
                    kind = runtime_execution_kind(rid)
        if (runtime_credential_id(rid) or 0) == 0:
            _reply = "⚠️ 未配置远端引擎，任务会话需先在 Agent 配置中绑定远端引擎"
            add_message(conv_id, "agent", _reply, plugins=_plugins)
            await _push_reply_to_feishu(conv, user, _reply)
            return StreamingResponse(
                iter([f"data: {json.dumps({'type': 'done', 'text': _reply, 'conversation_id': conv_id})}\n\n"]),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        from src.domains.runtime.engine.service import chat_target_claimable_reason
        _unclaim_4742 = chat_target_claimable_reason(rid)
        if _unclaim_4742:
            _reply = ("⚠️ 目标引擎当前不可认领任务，请稍后重试或到 Agent Runtimes 页检查引擎状态"
                      f"（reason={_unclaim_4742}）")
            log.warning(f"Chat stream enqueue rejected: runtime={rid} unclaimable "
                        f"reason={_unclaim_4742} (Issue #4742)")
            add_message(conv_id, "agent", _reply, plugins=_plugins)
            await _push_reply_to_feishu(conv, user, _reply)
            return StreamingResponse(
                iter([f"data: {json.dumps({'type': 'done', 'text': _reply, 'conversation_id': conv_id, 'error_code': 'ENGINE_UNCLAIMABLE', 'retryable': True})}\n\n"]),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        import json as _json
        from src.domains.runtime.engine.service import enqueue_task, wait_task_terminal
        from src.api.session_store import get_or_create_agent_session

        session = get_or_create_agent_session(f"chat:{user['id']}", "chat", backend_name, runtime_id=rid)
        runtime_id = rid

        async def event_stream():
            yield f"data: {json.dumps({'type': '思考中', 'text': '', 'conversation_id': conv_id})}\n\n"
            final_text = ""
            new_sid = runtime_session_id
            if runtime_id:
                tid = enqueue_task(
                    agent_session_id=session.get("id") or "",
                    runtime_id=runtime_id,
                    event_seq=None, issue_id="",
                    repo_key=repo_key or f"chat:{user['id']}", agent_type="chat",
                    skill=skill_name or "chat",
                    skill_id=skill_id,
                    prompt=prompt, cwd=_get_chat_cwd(user["id"], repo_key, conv_id),
                    runtime_session_id=runtime_session_id,
                    event_type="chat",
                    account=user.get("username") or "", user_id=user["id"],
                    user_gitcode_token="",
                    pool_engine_ids=json.dumps([runtime_id]), pool_engine_source="auto",
                    pool_explicit=1,
                    env_extra={**chat_session_env_extra(
                                  user["id"], conv_id, repo_key, runtime_id=runtime_id,
                                  issue_number=(conv or {}).get("issue_number") or ""),
                               **resolve_task_server_env(runtime_id)},
                )
                log.info(f"Chat stream enqueued: task={tid} user={user['id']} conv={conv_id}")
                task = await wait_task_terminal(tid)
                final_text = task.get("result_text") or ""
                try:
                    usage = _json.loads(task.get("usage_json") or "{}") or {}
                    new_sid = usage.get("session_id") or runtime_session_id
                except Exception:
                    new_sid = runtime_session_id
                if final_text:
                    yield f"data: {json.dumps({'type': '生成中', 'text': final_text, 'conversation_id': conv_id})}\n\n"
            else:
                log.warning(f"Chat stream: no runtime for backend={backend_name}, fallback reply")

            if not final_text:
                final_text = f"收到您的消息：「{body.message}」\n\n当前使用 {backend_name} 后端处理。"
            add_message(conv_id, "agent", final_text, task_id=chat_task_id, generate_status=2, plugins=_plugins)
            touch_conversation(conv_id)
            await _push_reply_to_feishu(conv, user, final_text)
            if new_sid and new_sid != runtime_session_id:
                update_conversation(conv_id, runtime_session_id=new_sid)
            yield f"data: {json.dumps({'type': 'done', 'text': final_text, 'conversation_id': conv_id})}\n\n"

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
        )

    from src.domains.runtime.engine.executor import stream_chat_agent

    async def event_stream():
        q = asyncio.Queue()
        loop = asyncio.get_running_loop()
        captured_session = ""

        def agent_worker():
            nonlocal captured_session
            _worker_final_text = ""
            _stream_error_detail = ""
            log.info(f"[Agent:chat|user:{user['username']}|repo:{repo_key}] agent_worker starting (backend={backend_name})")
            if not _CHAT_AGENT_SEMAPHORE.acquire(blocking=True):
                log.warning(f"[Agent:chat|user:{user['username']}] semaphore NOT acquired (exhausted)")
                return
            collected = []
            worker_error = ""
            from src.domains.insight.public import master_run
            _mu = master_run("chat", chat_task_id, engine=backend_name,
                            cwd=_get_chat_cwd(user["id"], repo_key, conv_id),
                            session_id=runtime_session_id,
                            attr={"repo_key": repo_key, "scene_id": conv_id,
                                  "agent_type": "chat", "user_id": user["id"],
                                  "engine_id": int(rid or 0)})
            _mu.start()
            try:
                for evt_type, data in stream_chat_agent(
                    prompt=prompt, cwd=_get_chat_cwd(user["id"], repo_key, conv_id), session_id=runtime_session_id,
                    backend_name=backend_name, user_id=user["id"],
                    account=user["username"], user_token=gitcode_token, agent_name="Chat Agent",
                    agent_label=f"[Agent:chat|user:{user['username']}]",
                    repo_key=repo_key,
                    env_extra=chat_session_env_extra(
                        user["id"], conv_id, repo_key, runtime_id=rid,
                        issue_number=(conv or {}).get("issue_number") or ""),
                ):
                    _mu.feed(evt_type, data)
                    if evt_type == "step_start":
                        log.info(f"  ▶ {data}")
                    elif evt_type == "text":
                        t = data.get("text", "") if isinstance(data, dict) else str(data)
                        if t:
                            collected.append(t)
                        log.info(f"  💬 {data[:120]}")
                    elif evt_type == "reasoning":
                        log.info(f"  🤔 {data[:120]}")
                    elif evt_type == "tool_use":
                        log.info(f"  🔧 {str(data)[:150]}")
                    elif evt_type == "step_finish":
                        log.info(f"  ✅ {data}")
                    elif evt_type == "done":
                        log.info(f"  ✅ Done: exit={data.get('exit_code')}, text_len={len(data.get('text',''))}")

                    if evt_type == "done" and isinstance(data, dict):
                        nsid = data.get("oc_session_id", "")
                        if nsid:
                            captured_session = nsid
                        done_text = data.get("text", "")
                        if done_text:
                            _worker_final_text = done_text
                        _d_errs = data.get("errors") or []
                        _d_stderr = data.get("stderr") or ""
                        if _d_errs:
                            _stream_error_detail = " ".join(str(e) for e in _d_errs) + " " + str(_d_stderr)
                        elif _d_stderr:
                            _stream_error_detail = str(_d_stderr)
                    elif evt_type == "text":
                        text_val = data.get("text", "") if isinstance(data, dict) else str(data)
                        if text_val:
                            _worker_final_text += text_val
                    loop.call_soon_threadsafe(q.put_nowait, (evt_type, data))
            except Exception as e:
                import traceback as _tb
                log.warning(f"[Agent:chat|user:{user['username']}] agent_worker EXC: {e}")
                _tb.print_exc()
                _stream_error_detail = str(e)[:500]
                loop.call_soon_threadsafe(q.put_nowait, ("error", str(e)))
            finally:
                try:
                    final_text = "".join(collected).strip()
                    if not final_text and not worker_error:
                        final_text = f"收到您的消息：「{body.message}」\n\n当前使用 {backend_name} 后端处理。"
                    if final_text:
                        add_message(conv_id, "agent", final_text, plugins=_plugins)
                        touch_conversation(conv_id)
                        if captured_session:
                            update_conversation(conv_id, runtime_session_id=captured_session)
                except Exception as e:
                    log.warning(f"[Agent:chat|user:{user['username']}] persist reply failed: {e}")
                if repo_key and _stream_error_detail:
                    _err_lower = _stream_error_detail.lower()
                    _is_401 = is_auth_401_error(_err_lower)
                    if _is_401:
                        try:
                            from src.kernel.token_service import detect_and_mark_repo_token_expired
                            _stream_error_code = detect_and_mark_repo_token_expired(repo_key) or ""
                            if _stream_error_code:
                                log.warning(f"[Agent:chat|user:{user['username']}] token expired during stream (error_code={_stream_error_code}), repo={repo_key}")
                        except Exception as _se:
                            log.warning(f"[Agent:chat|user:{user['username']}] stream post-exec 401 detect failed: {_se}")
                log.info(f"[Agent:chat|user:{user['username']}] agent_worker finished")
                if _worker_final_text:
                    try:
                        add_message(conv_id, "agent", _worker_final_text, task_id=chat_task_id, generate_status=2, plugins=_plugins)
                        touch_conversation(conv_id)
                        log.info(f"[Agent:chat|user:{user['username']}] DB saved in finally (task_id={chat_task_id}, final_text_len={len(_worker_final_text)})")
                    except Exception as _de:
                        log.warning(f"[Agent:chat|user:{user['username']}] DB save in finally failed: {_de}")
                else:
                    try:
                        add_message(conv_id, "agent", "（无返回内容）", task_id=chat_task_id, generate_status=3, plugins=_plugins)
                        touch_conversation(conv_id)
                    except Exception as _de:
                        log.warning(f"[Agent:chat|user:{user['username']}] DB save (empty) in finally failed: {_de}")
                loop.call_soon_threadsafe(q.put_nowait, None)
                _CHAT_AGENT_SEMAPHORE.release()
                _mu.finish(session_id=captured_session)

        _agent_future = loop.run_in_executor(None, agent_worker)
        await asyncio.sleep(0.1)

        yield f"data: {json.dumps({'type': '思考中', 'text': '', 'conversation_id': conv_id})}\n\n"

        final_text = ""
        _last_sse = 0.0
        while True:
            try:
                item = await asyncio.wait_for(q.get(), timeout=60)
            except asyncio.TimeoutError:
                if not final_text:
                    yield f"data: {json.dumps({'type': 'error', 'text': '⚠️ Agent 长时间无响应，未收到回复，请稍后重试。', 'conversation_id': conv_id})}\n\n"
                return
            if item is None:
                break
            evt_type, data = item
            if evt_type == "text":
                text = data.get("text", "") if isinstance(data, dict) else str(data)
                if text:
                    final_text += text
                    _last_sse = time.time()
                    yield f"data: {json.dumps({'type': '生成中', 'text': final_text, 'conversation_id': conv_id})}\n\n"
            elif evt_type == "error":
                err_msg = str(data)
                yield f"data: {json.dumps({'type': 'error', 'text': f'后端错误: {err_msg}', 'conversation_id': conv_id})}\n\n"
                return
            elif evt_type == "done":
                if not final_text:
                    done_text = data.get("text", "") if isinstance(data, dict) else ""
                    if done_text:
                        final_text = done_text
                break
            elif _last_sse and (time.time() - _last_sse) > 15:
                _last_sse = time.time()
                yield f": ping\n\n"

        if not final_text:
            final_text = f"收到您的消息：「{body.message}」\n\n当前使用 {backend_name} 后端处理。"

        add_message(conv_id, "agent", final_text, task_id=chat_task_id, generate_status=2, plugins=_plugins)
        touch_conversation(conv_id)
        await _push_reply_to_feishu(conv, user, final_text)
        if captured_session and not runtime_session_id:
            update_conversation(conv_id, runtime_session_id=captured_session)
        yield f"data: {json.dumps({'type': 'done', 'text': final_text, 'conversation_id': conv_id, 'task_id': chat_task_id})}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive",
                 "X-Accel-Buffering": "no"},
    )

def _enqueue_chat(user, conv_id, message, repo_key, skill_name, skill_id, gitcode_token, image_data="", video_data="", plugins=None, file_data=""):
    """M2 D5：chat 入队 + 轮询任务状态（打字机效果降级，见 implementation-plan §三）。

    返回 {task_id, reply(占位), conversation_id}；前端轮询 GET /api/runtime/tasks/{id}/status。
    """
    from src.domains.runtime.engine.service import enqueue_task, get_execution_mode
    from src.api.session_store import get_or_create_agent_session
    from src.kernel.config import log as _log
    import os as _os
    cfg = _get_chat_config(user["id"])
    backend_name = cfg.get("backend", "")
    if not backend_name:
        return {"reply": CHAT_ENGINE_UNAVAILABLE_REPLY, "conversation_id": conv_id}
    runtime_id = cfg.get("runtime_id") or 0
    _cfg_uid = cfg.get("engine_uid") or ""
    if _cfg_uid and runtime_id:
        try:
            from src.domains.mgmt.public import get_runtime_id_by_engine_uid
            runtime_id = get_runtime_id_by_engine_uid(_cfg_uid) or runtime_id
        except Exception:
            pass
    if not runtime_id:
        try:
            from src.domains.runtime.engine.engine_select import resolve_chat_engine
            runtime_id = resolve_chat_engine(user.get("id") or 0, user.get("username") or "",
                                              repo_key, "chat") or 0
        except Exception:
            runtime_id = 0
    if not runtime_id:
        return {"reply": CHAT_ENGINE_UNAVAILABLE_REPLY, "conversation_id": conv_id}
    session = get_or_create_agent_session(f"chat:{user['id']}", "chat", backend_name, runtime_id=runtime_id)
    from src.domains.runtime.engine.service import runtime_credential_id
    if (runtime_credential_id(runtime_id) or 0) == 0 and backend_name:
        from src.kernel.session_manager import _resolve_chat_runtime_id
        _rid2 = _resolve_chat_runtime_id(backend_name) or 0
        if _rid2:
            runtime_id = _rid2
    if (runtime_credential_id(runtime_id) or 0) != 0:
        from src.domains.runtime.engine.service import _remote_runtime_ready
        if not _remote_runtime_ready(runtime_id) and backend_name:
            from src.kernel.session_manager import _resolve_chat_runtime_id
            _rid3 = _resolve_chat_runtime_id(backend_name) or 0
            if _rid3 and _remote_runtime_ready(_rid3):
                runtime_id = _rid3
    if (runtime_credential_id(runtime_id) or 0) == 0:
        return {"reply": "⚠️ 未配置远端引擎，任务会话需先在 Agent 配置中绑定远端引擎", "conversation_id": conv_id}
    from src.domains.runtime.engine.service import chat_target_claimable_reason
    _unclaim_4742 = chat_target_claimable_reason(runtime_id)
    if _unclaim_4742:
        _log.warning(f"Chat enqueue rejected: runtime={runtime_id} unclaimable "
                     f"reason={_unclaim_4742} (Issue #4742)")
        return {"reply": "⚠️ 目标引擎当前不可认领任务，请稍后重试或到 Agent Runtimes 页检查引擎状态",
                "conversation_id": conv_id,
                "error_code": "ENGINE_UNCLAIMABLE", "reason": _unclaim_4742, "retryable": True}

    cwd = _get_chat_cwd(user["id"], repo_key, conv_id)
    _os.makedirs(cwd, exist_ok=True)
    conv = get_conversation(conv_id) if conv_id else None
    history = get_messages(conv_id, limit=10) if conv_id else []
    acc = _get_acc(user.get("username") or "") or {}
    _rsid = session.get("runtime_session_id") or ""
    _rsid, has_valid_session = _engine_aware_session_gate(cfg, _rsid)
    prompt, _ = _build_chat_prompt_for(cfg, user, acc, history, repo_key, conv, message,
                                       skill_name, skill_id, runtime_id=runtime_id,
                                       has_valid_session=has_valid_session,
                                       plugins=plugins)
    if image_data:
        prompt += "\n\n" + _understand_image(image_data)
    if video_data:
        prompt += "\n\n" + _understand_video(video_data)
    if file_data:
        prompt += "\n\n" + _understand_files(file_data)
    tid = enqueue_task(
        agent_session_id=session.get("id") or "",
        runtime_id=runtime_id,
        event_seq=None, issue_id="",
        repo_key=f"chat:{user['id']}", agent_type="chat", skill=skill_name or "chat",
        skill_id=skill_id,
        prompt=prompt, cwd=cwd,
        runtime_session_id=_rsid,
        event_type="chat", account=user.get("username") or "", user_id=user["id"],
        repo_gitcode_token="",
        pool_engine_ids=json.dumps([runtime_id]), pool_engine_source="auto",
        pool_explicit=1,
        env_extra={**chat_session_env_extra(
                      user["id"], conv_id, repo_key, runtime_id=runtime_id,
                      issue_number=(conv or {}).get("issue_number") or ""),
                   **resolve_task_server_env(runtime_id)},
    )
    _log.info(f"Chat enqueued: task={tid} user={user['id']} conv={conv_id} mode={get_execution_mode()}")
    return {"task_id": tid, "reply": "", "conversation_id": conv_id, "queued": True}

@router.post("/feedback", operation_id="chat_feedback", summary="Submit feedback", description="Submits feedback on a chat turn (seq + type + comment).")
def submit_feedback(body: FeedbackBody, user: dict = Depends(require_no_session_token)):
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        try:
            c.execute("SELECT repo_key, event_type, title, payload FROM events WHERE seq=?", (body.seq,))
            row = c.fetchone()
        except Exception:
            row = None

    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "事件未找到"})

    repo_key = row[0]
    a2a_event = {
        "type": "user_feedback",
        "source": "chat_agent",
        "target": "vod",
        "payload": {
            "source_seq": body.seq,
            "feedback_type": body.feedback_type,
            "comment": body.comment,
            "user": user["username"],
        }
    }

    from src.domains.mgmt.public import get_repo_token_with_refresh
    bot_token = get_repo_token_with_refresh(repo_key) if repo_key else ""

    return {
        "message": "反馈已提交（⚠️ 已废弃：请改用 Event 对话 POST /api/events/{seq}/chat）",
        "deprecated": True,
        "a2a_event": a2a_event,
        "bot_token_available": bool(bot_token),
    }



def _ar_engine_uid(rid) -> str:
    """Issue #868 前端 uid 消费：runtime_id → engine_uid（旧库缺列/行不存在降级 ''）。"""
    try:
        rid = int(rid or 0)
    except (TypeError, ValueError):
        return ""
    if not rid:
        return ""
    try:
        row = _rt.read_one_any("chat_engine_uid_by_id", (rid,))
        return (row[0] or "") if row else ""
    except Exception:
        return ""


def _chat_dedupe_backends(backends: list[dict]) -> list[dict]:
    """按引擎唯一键去重（Issue #400）：个人机器 user/repo 双档或历史重复行合并为单条。

    键语义与 src/domains/runtime/engine/engine_select.engine_unique_key 对齐（本机直连以
    **类型名+runtime_id** 为键——多主控机同名直连引擎是两台不同机器，不能按类型名
    互并，否则前端下拉只剩一台 master 的引擎；个人/远端以实例名为键）；
    保留首个出现项（查询 id 排序下的权威行）。
    """
    seen: set = set()
    out: list[dict] = []
    for b in backends:
        scope = (b.get("scope") or "").strip().lower()
        nm = (b.get("name") or "").strip()
        if not nm:
            out.append(b)
            continue
        if scope == "local":
            key = f"local:{nm.lower()}#{int(b.get('runtime_id') or 0)}"
        else:
            key = f"{scope}:{nm.lower()}"
        if key in seen:
            continue
        seen.add(key)
        out.append(b)
    return out

def _chat_selected_engine(cfg: dict, backends: list[dict]) -> dict | None:
    """解析唯一选中引擎（Issue #400 单选语义）。

    以会话引擎指针（cfg.runtime_id）为权威：
    1. 指针命中候选列表（含个人实例）→ 返回该候选；
    2. 指针指向列表外引擎（已配置的远端/其它仓库引擎）→ 按 runtime_id 反查 agent_runtimes；
    3. 指针缺失/失效 → 按 backend 名精确匹配（本机直连类型名/user 实例名），
       不做前缀匹配（杜绝多个候选同时命中 —— 多选显示根因）。

    返回单一 dict（与 _backends 项同构）或 None；绝不返回数组。
    """
    rid = int(cfg.get("runtime_id") or 0)
    backend = (cfg.get("backend") or "").strip()
    if rid:
        for b in backends:
            if int(b.get("runtime_id") or 0) == rid:
                return b
        try:
            from src.domains.runtime.engine.instances import instance_name
            row = _rt.read_one_any("chat_engine_by_id", (rid,))
            if row and row[0]:
                ename, ver, dev, owner, cid, rscope = row
                cid = cid or 0
                rscope = (rscope or "global") if cid else "local"
                if cid:
                    ins = instance_name(ename, dev or "", cid)
                    return {"name": ins, "display_name": f"{ins} · {ename} v{ver or ''}",
                            "scope": rscope, "owner": owner or "", "runtime_id": rid,
                            "engine_uid": _ar_engine_uid(rid)}
                return {"name": ename, "display_name": f"{ename} v{ver or ''}（本机直连）",
                        "scope": "local", "owner": "", "runtime_id": rid,
                        "engine_uid": _ar_engine_uid(rid)}
        except Exception:
            pass
    if not backend:
        return None
    for b in backends:
        if b.get("name") == backend:
            return b
    for b in backends:
        if b.get("scope") == "local" and b.get("name") and b["name"].lower() == backend.lower():
            return b
    return None

@router.get("/config", operation_id="chat_config_get", summary="Get chat config", description="Returns chat config (backend/settings/personal engines).")
def get_chat_config(user: dict = Depends(require_no_session_token), repo: str = ""):
    cfg = _get_chat_config(user["id"])
    from src.domains.runtime.engine.instances import instance_name
    from src.domains.mgmt.public import is_known_engine_name
    from src.kernel.session_manager import db, db_lock
    backends = []
    engines_degraded = False
    engines_unavailable_reason = ""
    import time as _time_chat
    from src.domains.runtime.public import (derive_runtime_health, derive_local_runtime_health,
                                            query_engines_status)
    _now_chat = _time_chat.time()
    _uname = user.get("username") or ""
    try:
        _cands = []
        for _scope in ("local", "user", "repo", "global"):
            if _scope == "user":
                _st = query_engines_status(repo, "user", agent_type="chat", username=_uname,
                                           user_id=(user.get("id") or 0))
            elif _scope == "repo":
                _st = query_engines_status(repo, "repo", agent_type="chat", username=_uname)
            else:
                _st = query_engines_status(repo, _scope, agent_type="chat")
            if _st.get("degraded"):
                engines_degraded = True
                if not engines_unavailable_reason:
                    engines_unavailable_reason = str(_st.get("reason") or "query_failed")
                continue
            _cands += (_st.get("engines") or [])
        _seen_rid = set()
        for e in _cands:
            _rid = int(e.get("runtime_id") or 0)
            if not _rid or _rid in _seen_rid:
                continue
            _seen_rid.add(_rid)
            _cid = int(e.get("credential_id") or 0)
            _sc = "local" if _cid == 0 else (e.get("scope") or "global")
            if _sc not in ("local", "user", "repo", "global"):
                _sc = "global"
            _status = (derive_local_runtime_health(bool(e.get("installed")), bool(e.get("healthy")))
                       if _cid == 0
                       else derive_runtime_health(e.get("status"), e.get("last_seen_at") or "", _now_chat))
            _dev = e.get("device_name") or (e.get("host_name") or "" if _cid == 0 else "")
            ins = instance_name(e.get("name") or "", _dev, _cid)
            if _sc == "local":
                _label = (e.get("name") or "")
                _label += (f"（{(e.get('host_name') or '').replace('ecs-grape-', '')} 直连）"
                           if (e.get("host_name") or "") else "（本机直连）")
                _bname = e.get("name") or ""
            else:
                _label = f"{ins} · {e.get('name') or ''}"
                _bname = ins
            backends.append({"name": _bname, "display_name": _label, "scope": _sc,
                             "owner": _dev or (e.get("owner_name") or ""),
                             "runtime_id": _rid, "engine_uid": e.get("engine_uid") or "",
                             "status": _status, "healthy": bool(e.get("healthy")),
                             "disabled": str(_status) not in ("online",),
                             "credential_id": _cid})
    except Exception as _e:  # noqa: BLE001 - 取数失败不阻断配置接口，但必须留痕
        engines_degraded = True
        if not engines_unavailable_reason:
            engines_unavailable_reason = "query_failed"
        log.warning(f"chat config: role engines unavailable ({engines_unavailable_reason}): {_e}")
        try:
            for _rid, ename, ver, _hn in _rt.read_all_any("chat_local_engines_legacy"):
                if not is_known_engine_name(ename or ""):
                    continue
                _label = f"{ename} v{ver or ''}"
                _label += f"（{_hn.replace('ecs-grape-', '')} 直连）" if _hn else "（本机直连）"
                backends.append({"name": ename, "display_name": _label, "scope": "local",
                                 "owner": _hn, "runtime_id": _rid, "engine_uid": "",
                                 "status": "online", "healthy": True, "disabled": False,
                                 "credential_id": 0})
        except Exception as _e2:  # noqa: BLE001
            log.warning(f"chat config: legacy local engines unavailable: {_e2}")
    chat_skills = []
    from src.kernel.repo_key import to_repo_key
    _rk_candidates = []
    if repo:
        from src.kernel.repo_key import repo_key_candidates
        _rk_candidates = repo_key_candidates(repo)
    try:
        _uid = str(user["id"])
        for r in _rt.read_all_any("chat_skills_all"):
            _sk, _dn, _desc, _path, _scope, _owner = r
            _scope = _scope or ""
            if _scope == "official":
                pass
            elif _scope == "user" and str(_owner) == _uid:
                pass
            elif _scope == "repo" and _rk_candidates and str(_owner) in _rk_candidates:
                pass
            else:
                continue
            chat_skills.append({"name": _sk, "display_name": _dn or _sk, "description": _desc,
                                "skill_path": _path or _sk, "scope": _scope})
    except Exception as _e:  # noqa: BLE001
        log.warning(f"chat config: skills unavailable: {_e}")

    _inst = _active_im_installation(user["id"])
    im_provider = str((_inst or {}).get("channel_type", "") or "").strip().lower()
    if im_provider not in _IM_PROVIDERS:
        im_provider = "feishu"
    _user_installs = _user_im_installations(user["id"])

    def _im_echo(provider: str) -> dict:
        entry = _user_installs.get(provider) or {}
        cfg = entry.get("config") or {}
        app_id = str(cfg.get("app_id", "") or "")
        secret = str(cfg.get("app_secret", "") or "")
        echo_app_id = app_id
        if provider in ("slack", "telegram") and app_id:
            echo_app_id = "********"
        return {
            "connected": bool(app_id),
            "app_id": echo_app_id,
            "app_secret_exists": bool(secret),
            "installation_status": str(entry.get("status", "") or ""),
        }

    skill_scope = cfg.get("skill_scope", "")
    if not skill_scope and cfg.get("skill_id"):
        try:
            row = _rt.read_one_any("chat_skill_scope_by_id", (cfg["skill_id"],))
            skill_scope = row[0] if row else ""
        except Exception:  # noqa: BLE001 - 回显失败不影响配置返回
            pass

    backends = _chat_dedupe_backends(backends)
    selected_engine = _chat_selected_engine(cfg, backends)

    return {
        "backend": {
            "type": cfg.get("backend", ""),
        },
        "bound": bool(cfg.get("bound", True)),
        "reason": cfg.get("reason", "") or "",
        "selectedEngine": selected_engine,
        "skill": cfg.get("skill", ""),
        "skill_id": cfg.get("skill_id", 0) or 0,
        "skill_scope": skill_scope,
        "plugins": cfg.get("plugins", []) or [],
        "_backends": backends,
        "engines_degraded": engines_degraded,
        "degraded": engines_degraded,
        "engines_unavailable_reason": engines_unavailable_reason,
        "_skills": chat_skills,
        "im": {
            "provider": im_provider,
            "feishu": _im_echo("feishu"),
            "wecom": _im_echo("wecom"),
            "dingtalk": _im_echo("dingtalk"),
            "slack": _im_echo("slack"),
            "telegram": _im_echo("telegram"),
            "wechat": _im_echo("wechat"),
        }
    }

def _purge_chat_im_binding(user_id: int, gitcode_user: str, old_app_id: str,
                            provider: str = "feishu") -> None:
    """Chat IM 解绑清理（Issue #294，#956 补 provider 维度）：注册表释放 + 渠道会话清理。

    - 该 app_id 无其他活跃安装引用 → 清空该 app 的飞书映射（A2 收尾：不再有 legacy 登记行）；
    - 飞书（provider=feishu）才清空 unified_user_mapping 的 open_id/feishu_name/app_id
      （app 级 open_id 为飞书专属概念，钉钉解绑不碰）；
    - 仍被其他用户引用 → 只清空当前用户自己的映射行（仅飞书）；
    - 该渠道（im_channel_id=old_app_id）的 chat_conversations 一律删除（对齐换绑清理逻辑）；
    - repo_im_group_binding / bot_seen_messages 与渠道无关，一律清理；
    - feishu_onboard_task 为飞书扫码专属，仅 feishu 解绑清理（钉钉无此链路）。
    """
    if not old_app_id:
        return
    from datetime import datetime as _dt
    from src.kernel.session_manager import db as _db, db_lock as _db_lock
    try:
        other_refs = 0
        try:
            other_refs = mgmt_public.installation_other_refs_any(old_app_id, str(user_id))
        except Exception as e:
            log.warning(f"Chat IM: installation ref check failed: {e}")
        _now = _dt.now().isoformat()
        is_feishu = (provider or "feishu").strip().lower() == "feishu"
        from src.kernel.domain_read import mgmt_lib as _mgmt_lib_ct
        _mg_ct = _mgmt_lib_ct(foreign_only=True)
        _um_via_lib = False
        _res_ct: dict = {}
        if _mg_ct is not None and is_feishu:
            try:
                from src.kernel import cross_write as _xw_ct
                if other_refs == 0:
                    _res_ct = _xw_ct.submit(
                        "mgmt", "user_mapping_feishu_clear",
                        _xw_ct.unique_key(f"um-clear-app:{old_app_id}"), {"app_id": old_app_id},
                        lambda: _mg_ct.clear_user_mapping_feishu(app_id=old_app_id))
                    _um_via_lib = True
                elif gitcode_user:
                    _res_ct = _xw_ct.submit(
                        "mgmt", "user_mapping_feishu_clear",
                        _xw_ct.unique_key(f"um-clear-user:{user_id}"), {"user_id": str(user_id)},
                        lambda: _mg_ct.clear_user_mapping_feishu(user_id=str(user_id)))
                    _um_via_lib = True
                if _um_via_lib and _res_ct.get("status") == "failed":
                    log.warning(f"Chat IM: user mapping clear queued for retry: {_res_ct.get('error')}")
            except Exception as _e_ct:
                _um_via_lib = False
                log.warning(f"Chat IM: user mapping clear via lib failed, fallback to owner primitive: {_e_ct}")
        if not _um_via_lib:
            if other_refs == 0:
                if is_feishu:
                    mgmt_public.clear_user_mapping_feishu_any(app_id=old_app_id, updated_at=_now)
            elif gitcode_user and is_feishu:
                mgmt_public.clear_user_mapping_feishu_any(user_id=str(user_id), updated_at=_now)

        _rt.exec_any("conversation_delete_by_im", (old_app_id,))
        _rt.exec_any("repo_im_delete_by_app", (old_app_id,))
        _rt.exec_any("bot_seen_delete_by_app", (old_app_id,))
        _ot_via_lib = False
        if is_feishu and _mg_ct is not None:
            try:
                from src.kernel import cross_write as _xw_ot
                _res_ot = _xw_ot.submit(
                    "mgmt", "feishu_onboard_task_delete",
                    _xw_ot.unique_key(f"onboard-task-delete:{old_app_id}"), {"app_id": old_app_id},
                    lambda: _mg_ct.delete_feishu_onboard_task(old_app_id))
                _ot_via_lib = True
                if _res_ot.get("status") == "failed":
                    log.warning(f"Chat IM: feishu_onboard_task delete queued for retry: "
                                f"{_res_ot.get('error')}")
            except Exception as _e_ot:
                _ot_via_lib = False
                log.warning(f"Chat IM: feishu_onboard_task delete via lib failed, fallback: {_e_ot}")
        if is_feishu and not _ot_via_lib:
            mgmt_public.delete_feishu_onboard_task_any(old_app_id)
        log.info(f"Chat IM: unbound old app_id={_safe_im_app_ref(old_app_id, provider)} provider={provider} user={user_id} (other_refs={other_refs})")
    except Exception as e:
        log.warning(f"Chat IM: unbind cleanup failed: {e}")

@router.put("/config", operation_id="chat_config_update", summary="Update chat config", description="Updates chat config.")
async def update_chat_config(body: dict, request: Request,
                             user: dict = Depends(require_no_session_token), repo: str = ""):
    im = body.get("im", {})
    provider = str(im.get("provider") or "").strip().lower()
    if provider and provider not in _IM_PROVIDERS:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"暂不支持该 IM 渠道：{provider}（当前支持 feishu / dingtalk / wecom / slack / telegram / wechat）"})
    channel = im.get(provider) if provider else None
    if channel is None and not provider:
        if "feishu" in im:
            provider, channel = "feishu", im["feishu"]
        elif "dingtalk" in im:
            provider, channel = "dingtalk", im["dingtalk"]
    if provider and channel is None:
        channel = {"app_id": im.get("app_id", ""), "app_secret": im.get("app_secret", "")}
    if not isinstance(channel, dict):
        channel = {}
    if str(channel.get("app_id") or "") == "********":
        channel = dict(channel)
        channel["app_id"] = str((_get_provider_installation(user["id"], provider).get("config") or {}).get("app_id", "") or "")
    if provider == "telegram" and channel.get("app_id") and not channel.get("app_secret"):
        channel = dict(channel)
        channel["app_secret"] = channel["app_id"]
    if provider == "wechat" and channel.get("app_id") and not channel.get("app_secret"):
        _wechat_existing_cfg = {}
        try:
            _wechat_existing_cfg = (_get_provider_installation(user["id"], "wechat") or {}).get("config") or {}
        except Exception as _e:      # noqa: BLE001 - 读不到已有安装时按「无令牌」处理
            log.warning(f"Chat IM: wechat existing installation read failed: {_e}")
            _wechat_existing_cfg = {}
        _wechat_token = str(_wechat_existing_cfg.get("bot_token") or "")
        if not _wechat_token or _wechat_token == str(_wechat_existing_cfg.get("app_id") or ""):
            channel = dict(channel)
            channel["app_secret"] = channel["app_id"]
    channel_hit = ("im" in body) and bool(provider) and (("feishu" in im) or ("dingtalk" in im) or "provider" in im)
    explicit_unbind = channel_hit and not channel.get("app_id")
    kwargs = {}
    _hit_prov = provider or "feishu"
    if channel_hit:
        _old_inst = _get_provider_installation(user["id"], _hit_prov)
        if explicit_unbind and not str(((_old_inst or {}).get("config") or {}).get("app_id", "") or ""):
            _old_inst = _active_im_installation(user["id"])
    else:
        _old_inst = _active_im_installation(user["id"])
    old_app_id = str((_old_inst.get("config") or {}).get("app_id", "") or "")
    old_channel = str((_old_inst or {}).get("channel_type", "") or "").strip().lower()
    if old_channel not in _IM_PROVIDERS:
        old_channel = _hit_prov if channel_hit else "feishu"

    if channel.get("app_id"):
        app_id = channel["app_id"]
        _holders = mgmt_public.installation_holders_any(app_id)
        if any(str(r[0]) == "repo" for r in _holders):
            raise HTTPException(status_code=400, detail={"code": 400, "message": "该凭证已被 VOD Agent 使用，不能同时绑定 Chat Agent 和 VOD Agent"})
        if any(str(r[0]) == "user" and str(r[1]) != str(user["id"]) for r in _holders):
            raise HTTPException(status_code=400, detail={"code": 400, "message": "该凭证已被其他用户使用，不能重复绑定"})

        if old_app_id and old_app_id != app_id:
            _rt.exec_any("conversation_delete_by_im", (old_app_id,))
            log.info(f"Chat IM: replaced old app_id={_safe_im_app_ref(old_app_id, old_channel)} "
                     f"with new app_id={_safe_im_app_ref(app_id, provider)}")
        log.info(f"Chat IM: saved im config for user={user['id']} provider={provider} "
                 f"app_id={_safe_im_app_ref(app_id, provider)}")
    elif explicit_unbind:
        kwargs["im_app_secret"] = ""
    if channel.get("app_secret") and channel["app_secret"] != "********":
        kwargs["im_app_secret"] = channel["app_secret"]

    if body.get("backend") is not None and body["backend"] != "":
        _be = body["backend"]
        if not isinstance(_be, str):
            raise HTTPException(status_code=400, detail={"code": 400, "message": "backend 必须为字符串"})
        kwargs["backend"] = _be
    _uid_applied = False
    _body_uid = body.get("engine_uid")
    if isinstance(_body_uid, str) and _body_uid.strip():
        from src.kernel.engine_uid import is_uid_str
        from src.domains.mgmt.public import get_runtime_id_by_engine_uid
        _u = _body_uid.strip().lower()
        if is_uid_str(_u):
            try:
                _rid_by_uid = get_runtime_id_by_engine_uid(_u)
            except Exception:
                _rid_by_uid = None
            if _rid_by_uid:
                kwargs["runtime_id"] = int(_rid_by_uid)
                _uid_applied = True
    if not _uid_applied and body.get("runtime_id") is not None:
        kwargs["runtime_id"] = body["runtime_id"]
    _rid_sel = kwargs.get("runtime_id")
    if _rid_sel is not None:
        try:
            from src.domains.runtime.engine.engine_select import engine_allows_role
            if int(_rid_sel or 0) and not engine_allows_role(int(_rid_sel), "chat"):
                raise HTTPException(status_code=400, detail={
                    "code": 400,
                    "error_code": "ENGINE_ROLE_MISMATCH",
                    "message": "该引擎未开启 Chat 角色（engine_capabilities 无 chat/all），不能作为 Chat 执行引擎",
                })
        except HTTPException:
            raise
        except Exception as _e:  # noqa: BLE001 - 校验自身异常放行（可用性优先）
            log.warning(f"chat config: chat-role check itself errored, save allowed: {_e}")
    if body.get("skill_id") is not None:
        skill_id = body["skill_id"]
        skill_name = ""
        skill_scope = ""
        if skill_id:
            from src.domains.mgmt.public import get_skill_by_id
            _sk = get_skill_by_id(skill_id)
            if _sk:
                skill_name = _sk.get("skill_name") or ""
                skill_scope = _sk.get("scope") or ""
            else:
                skill_id = 0
        kwargs["skill"] = skill_name
        kwargs["skill_id"] = skill_id
        kwargs["skill_scope"] = skill_scope
    elif body.get("skill") is not None:
        if not isinstance(body["skill"], str):
            raise HTTPException(status_code=400, detail={"code": 400, "message": "skill 必须为字符串"})
        kwargs["skill"] = body["skill"]
        skill_name = body["skill"]
        skill_scope = body.get("skill_scope", "")
        skill_id = 0
        if skill_name:
            def _find_skill(scope, owner_id=""):
                """精确按 scope(+owner) 查 skill_id，不走 official 优先（skill 归 runtime，走具名查询）"""
                if owner_id:
                    row = _rt.read_one_any("chat_skill_id_scope_owner",
                                           (skill_name, scope, owner_id))
                else:
                    row = _rt.read_one_any("chat_skill_id_scope", (skill_name, scope))
                return row[0] if row else 0

            if skill_scope == "repo" and repo:
                from src.kernel.repo_key import to_repo_key
                skill_id = _find_skill("repo", to_repo_key(repo))
            elif skill_scope == "user":
                skill_id = _find_skill("user", str(user["id"]))
            elif skill_scope == "official":
                skill_id = _find_skill("official")
            else:
                if repo:
                    from src.kernel.repo_key import to_repo_key
                    skill_id = _find_skill("repo", to_repo_key(repo))
                if not skill_id:
                    skill_id = _find_skill("user", str(user["id"]))
                if not skill_id:
                    skill_id = _find_skill("official")
        kwargs["skill_id"] = skill_id
        kwargs["skill_scope"] = skill_scope
    if body.get("plugins") is not None:
        _plugins_raw = body["plugins"]
        if not isinstance(_plugins_raw, list) or any(not isinstance(p, str) for p in _plugins_raw):
            raise HTTPException(status_code=400, detail={"code": 400, "message": "plugins 必须为字符串数组"})
        kwargs["plugins"] = _normalize_plugins(_plugins_raw)
    _set_chat_config(user["id"], **kwargs)

    if explicit_unbind and old_app_id:
        _purge_provider = old_channel
        if _purge_provider not in _IM_PROVIDERS:
            _purge_provider = "feishu"
        _purge_chat_im_binding(user["id"], user.get("username", ""), old_app_id, provider=_purge_provider)

    _new_app = str(channel.get("app_id") or "")
    if _new_app and old_app_id and old_app_id != _new_app:
        try:
            from src.kernel.session_manager import bind_feishu_identity
            bind_feishu_identity(user["id"], open_id="", app_id=_new_app)
            log.info(f"Chat IM: app changed {_safe_im_app_ref(old_app_id, old_channel)} -> "
                     f"{_safe_im_app_ref(_new_app, provider)}, reconciled unified_user_mapping (open_id cleared)")
        except Exception as e:
            log.warning(f"Chat IM: reconcile unified_user_mapping failed: {e}")

    _inst_problem = ""
    try:
        from src.domains.runtime.im.engine_wiring import revoke_installation, sync_installation
        _uid = str(user["id"])
        _old_channel = old_channel
        _revoke_app = old_app_id
        if explicit_unbind and not _revoke_app:
            try:
                _still_active = _get_provider_installation(user["id"], _old_channel) or {}
                _revoke_app = str((_still_active.get("config") or {}).get("app_id", "") or "")
            except Exception:
                _revoke_app = ""
        if explicit_unbind and _revoke_app:
            if not revoke_installation("user", owner_user_id=_uid, app_id=_revoke_app,
                                       channel_type=_old_channel):
                _inst_problem = "渠道安装未撤销（revoke 未命中）"
        elif _new_app:
            _extra = None
            if (provider or "") == "slack":
                _extra = {"bot_token": _new_app}
                _app_token = kwargs.get("im_app_secret", "") or ""
                if _app_token:
                    _extra["app_token"] = _app_token
            elif (provider or "") == "telegram":
                _extra = {"bot_token": _new_app}
            elif (provider or "") == "wechat":
                _wechat_secret = kwargs.get("im_app_secret", "") or ""
                if _wechat_secret and _wechat_secret != _new_app:
                    _extra = {"bot_token": _wechat_secret}
            if not sync_installation("user", owner_user_id=_uid, app_id=_new_app,
                                     app_secret=kwargs.get("im_app_secret", "") or "",
                                     channel_type=provider or "feishu",
                                     extra_config=_extra):
                _inst_problem = "渠道安装未写入（grape_t_channel_installation）"
        if _new_app and old_app_id and old_app_id != _new_app:
            if not revoke_installation("user", owner_user_id=_uid, app_id=old_app_id,
                                       channel_type=_old_channel):
                log.warning(f"Chat IM: revoke old installation missed (user={user['id']} "
                            f"app={_safe_im_app_ref(old_app_id, _old_channel)})")
    except Exception as e:
        log.warning(f"Chat IM: sync grape_t_channel_installation failed: {e}")
        _inst_problem = f"{type(e).__name__}: {e}"
    if _inst_problem:
        log.error(f"Chat IM: installation write failed user={user['id']} "
                  f"provider={_hit_prov}: {_inst_problem}")
        raise HTTPException(status_code=502, detail={
            "code": 502,
            "message": "IM 渠道配置未保存成功：服务端安装记录写入失败，请重试；若持续失败请联系管理员",
            "reason": _inst_problem,
        })

    if channel_hit:
        try:
            from src.domains.mgmt.public import log_audit as auth_audit
            _ip = ""
            try:
                _ip = (request.client.host if request.client else "") or ""
            except Exception:
                _ip = ""
            auth_audit(
                "im_installation_change",
                user_id=int(user["id"]),
                operator_id=int(user["id"]),
                ip=_ip,
                detail={"action": "unbind" if explicit_unbind else "credential_save",
                        "provider": _hit_prov,
                        "app_ref": _safe_im_app_ref(channel.get("app_id", "") or "", _hit_prov),
                        "scope": "repo" if repo else "user",
                        "repo": repo or ""},
            )
        except Exception as _ae:
            log.warning(f"Chat IM audit log failed: {_ae}")

    return {"message": "配置已更新"}

def _chat_model_retry_max() -> int:
    """Issue #6009：chat 公共池模型瞬时失败自动重试上限（默认 1，可用环境变量关闭）。"""
    try:
        return max(0, int(os.environ.get("GRAPE_CHAT_MODEL_RETRY_MAX", "1") or 1))
    except (TypeError, ValueError):
        return 1


def _format_chat_failure_text(enqueue_tid: str) -> str:
    """远端 chat 任务失败 → 友好提示（chat-remote-failure-hint-design §2.4）。

    失败原因此前只写 services.errors 列而此处只读 result_text（失败路径恒空），
    用户只见光秃秃「查询失败」。现统一走 friendly_failure_hint 输出
    「发生了什么 + 下一步行动」。enqueue_tid 取不到任务时给出稳定兜底文案。
    """
    try:
        from src.domains.runtime.engine.service import get_task, friendly_failure_hint
        tk = get_task(enqueue_tid) or {}
        hint, action = friendly_failure_hint(tk)
    except Exception:
        hint, action = "任务执行失败", "请稍后重试，必要时联系管理员查看 worker 日志"
    return f"查询失败：{hint}；{action}"


_EMPTY_RESULT_TEXT = "本轮未生成答复（引擎返回了空结果），请重试或检查引擎配置"


@router.post("/submit", operation_id="chat_submit", summary="Submit (task scenario)", description="Submits a chat query and immediately returns {task_id, conversation_id, status}; the agent runs in the background.")
async def chat_submit(body: ChatMessage, user: dict = Depends(require_no_session_token)):
    """提交 chat 查询 → 立即返回 {task_id, conversation_id, status}。

    学习 Admin AI submit/stream 分离：
    - submit 立即返回 task_id，后台 ChatTaskManager 执行 agent
    - 前端用 GET /task/{task_id}/stream 订阅 SSE（可断开重连，缓冲重放）
    - 页面切换/会话切换不中断后端执行
    """
    _capture_chat_main_loop()
    from src.api.chat_task_manager import ChatTaskManager
    from src.api.deps import get_user_token_for_repo

    conv_id = body.conversation_id
    if conv_id:
        conv = get_conversation(conv_id)
        if not conv or str(conv["user_id"]) != str(user["id"]):
            raise HTTPException(status_code=404, detail={"code": 404, "message": "对话不存在"})
    else:
        conv_id = create_conversation(user["id"], body.repo_key)
    conv = get_conversation(conv_id)
    _auto_title(conv, body.message)

    import uuid as _uuid
    chat_task_id = "chat_" + _uuid.uuid4().hex[:12]
    message_id = add_message(conv_id, "user", body.message + _build_image_markers(_save_chat_images(body.image_data, conv_id)) + _build_file_markers(_save_chat_files(body.file_data, conv_id)), task_id=chat_task_id, generate_status=1)
    mark_task_processing_by_conversation(conv_id)

    cfg = _get_chat_config(user["id"])
    backend_name = cfg.get("backend", "")
    skill_name = cfg.get("skill", "") or "chat"
    skill_id = cfg.get("skill_id", 0) or 0
    acc = _get_acc(user["username"]) or {}
    history = get_messages(conv_id, limit=20)
    repo_key = conv.get("repo_key", "") if conv else body.repo_key
    from src.api.deps import get_user_token_for_repo
    user_token = get_user_token_for_repo(repo_key, user["username"], user_id=user["id"])
    gitcode_token = _resolve_gitcode_token(user_token, repo_key)

    _plugins = _resolve_effective_plugins(body.plugins, cfg)
    _plugin_warnings = _validate_plugins(_plugins, repo_key)

    prompt, runtime_session_id = _build_chat_prompt_for(cfg, user, acc, history, repo_key, conv, body.message,
                                                        skill_name, skill_id, backend_name=backend_name,
                                                        plugins=_plugins)

    log.info(f"Chat submit: backend={backend_name or '(none)'}, skill={skill_name}, "
             f"has_token={bool(gitcode_token)}, user_msg={body.message[:100]}")

    if body.image_data:
        prompt += "\n\n" + _understand_image(body.image_data)

    if body.file_data:
        prompt += "\n\n" + _understand_files(body.file_data)

    _video_data = body.video_data

    if not backend_name:
        _reply = CHAT_ENGINE_UNAVAILABLE_REPLY
        add_message(conv_id, "agent", _reply, task_id=chat_task_id, generate_status=3, plugins=_plugins)
        await _push_reply_to_feishu(conv, user, _reply)
        return {"task_id": chat_task_id, "conversation_id": conv_id, "status": "error",
                "error": _reply}

    from src.domains.runtime.engine.service import runtime_execution_kind, EXEC_MODE_DIRECT, runtime_credential_id
    rid = cfg.get("runtime_id") or 0
    if not rid:
        try:
            from src.domains.runtime.engine.engine_select import resolve_chat_engine
            rid = resolve_chat_engine(user.get("id") or 0, user.get("username") or "",
                                       repo_key, "chat") or 0
        except Exception:
            rid = 0
    kind = runtime_execution_kind(rid)
    if (runtime_credential_id(rid) or 0) == 0:
        kind = EXEC_MODE_DIRECT

    if kind != EXEC_MODE_DIRECT:
        from src.domains.runtime.engine.service import _remote_runtime_ready
        if not _remote_runtime_ready(rid) and backend_name:
            from src.kernel.session_manager import _resolve_chat_runtime_id
            _rid3 = _resolve_chat_runtime_id(backend_name) or 0
            if _rid3 and _remote_runtime_ready(_rid3):
                rid = _rid3
                kind = runtime_execution_kind(rid)
        if (runtime_credential_id(rid) or 0) == 0:
            _reply = "⚠️ 未配置远端引擎，任务会话需先在 Agent 配置中绑定远端引擎"
            add_message(conv_id, "agent", _reply, task_id=chat_task_id, generate_status=3, plugins=_plugins)
            await _push_reply_to_feishu(conv, user, _reply)
            return {"task_id": chat_task_id, "conversation_id": conv_id, "status": "error",
                    "error": _reply}

    cwd = _get_chat_cwd(user["id"], repo_key, conv_id)

    if kind == EXEC_MODE_DIRECT:
        def agent_fn():
            """agent generator — yield 事件 + finally 写 DB"""
            from src.domains.runtime.engine.executor import stream_chat_agent
            from src.domains.insight.public import master_run
            _final_text = ""
            _new_sid = ""
            _ctm_error_detail = ""
            _last_error = ""
            _ctm_started = time.time()
            _mu = master_run("chat", chat_task_id, engine=backend_name, cwd=cwd,
                            attr={"repo_key": repo_key, "scene_id": conv_id,
                                  "agent_type": "chat", "user_id": user["id"],
                                  "engine_id": int(rid or 0)})
            _mu.start()
            if _video_data:
                yield ("step_start", "正在分析视频，可能需要 30-60 秒...")
                _vdesc = _understand_video(_video_data)
                if _vdesc:
                    prompt_with_video = prompt + "\n\n" + _vdesc
                else:
                    prompt_with_video = prompt
                yield ("step_finish", "视频分析完成")
            else:
                prompt_with_video = prompt
            try:
                for evt_type, data in stream_chat_agent(
                    prompt=prompt_with_video, cwd=cwd, session_id=runtime_session_id,
                    backend_name=backend_name, user_id=user["id"],
                    account=user["username"], user_token=gitcode_token,
                    agent_name="Chat Agent",
                    agent_label=f"[Agent:chat|user:{user['username']}]",
                    repo_key=repo_key,
                    env_extra=chat_session_env_extra(
                        user["id"], conv_id, repo_key, runtime_id=rid,
                        issue_number=(conv or {}).get("issue_number") or ""),
                    model_retry_max=_chat_model_retry_max(),
                ):
                    if is_task_recalled(chat_task_id):
                        log.info(f"[Chat submit] task recalled, break direct generation "
                                 f"task_id={chat_task_id}")
                        break
                    _mu.feed(evt_type, data)
                    if evt_type == "text":
                        text = data if isinstance(data, str) else (
                            data.get("text", "") if isinstance(data, dict) else str(data))
                        if text:
                            _final_text += text
                            yield ("text", text)
                    elif evt_type == "done":
                        if isinstance(data, dict):
                            done_text = data.get("text", "")
                            if done_text and not _final_text:
                                _final_text = done_text
                            nsid = data.get("oc_session_id", "")
                            if nsid:
                                _new_sid = nsid
                            _d_errs = data.get("errors") or []
                            _d_stderr = data.get("stderr") or ""
                            if _d_errs:
                                _ctm_error_detail = " ".join(str(e) for e in _d_errs) + " " + str(_d_stderr)
                            elif _d_stderr:
                                _ctm_error_detail = str(_d_stderr)
                        _done_payload = {"text": _final_text}
                        if not _final_text and (_last_error or _ctm_error_detail):
                            _elapsed_ms = int((time.time() - _ctm_started) * 1000)
                            try:
                                from src.domains.runtime.engine.model_failure import (
                                    classify_model_failure, format_user_message, log_failure)
                                _mf_done = classify_model_failure(
                                    (_ctm_error_detail or _last_error),
                                    data.get("exit_code") if isinstance(data, dict) else None)
                                log_failure(
                                    _mf_done, session_id=chat_task_id, model=backend_name,
                                    elapsed_ms=_elapsed_ms, source="chat_submit")
                                _final_text = format_user_message(
                                    _mf_done, elapsed_ms=_elapsed_ms, model=backend_name)
                                _done_payload = {
                                    "text": _final_text,
                                    "error_code": _mf_done.get("category"),
                                    "category": _mf_done.get("category"),
                                    "upstream_status": _mf_done.get("upstream_status"),
                                    "elapsed_ms": _elapsed_ms,
                                    "retryable": _mf_done.get("retryable"),
                                }
                            except Exception as _mfe:
                                log.warning(f"[Chat submit] model failure classify failed: {_mfe}")
                                _final_text = _last_error
                                _done_payload = {"text": _final_text}
                        yield ("done", _done_payload)
                    elif evt_type == "error":
                        _last_error = str(data)
                        _ctm_error_detail = str(data)[:500]
                        try:
                            from src.domains.runtime.engine.model_failure import (
                                classify_model_failure, format_user_message)
                            _mf_err = classify_model_failure(_last_error)
                            yield ("error", {
                                "text": format_user_message(
                                    _mf_err, model=backend_name),
                                "error_code": _mf_err.get("category"),
                                "category": _mf_err.get("category"),
                                "upstream_status": _mf_err.get("upstream_status"),
                                "retryable": _mf_err.get("retryable"),
                            })
                        except Exception:
                            yield ("error", str(data))
                    else:
                        yield (evt_type, data)
            finally:
                if repo_key and _ctm_error_detail:
                    _err_lower = _ctm_error_detail.lower()
                    _is_401 = is_auth_401_error(_err_lower)
                    if _is_401:
                        try:
                            from src.kernel.token_service import detect_and_mark_repo_token_expired
                            _ctm_error_code = detect_and_mark_repo_token_expired(repo_key) or ""
                            if _ctm_error_code:
                                log.warning(f"[Chat submit] token expired (error_code={_ctm_error_code}), repo={repo_key}")
                        except Exception as _ce:
                            log.warning(f"[Chat submit] 401 detect failed: {_ce}")
                if _final_text:
                    if is_task_recalled(chat_task_id):
                        log.info(f"[Chat submit] task recalled, skip DB save task_id={chat_task_id}")
                    else:
                        try:
                            add_message(conv_id, "agent", _final_text,
                                        task_id=chat_task_id, generate_status=2, plugins=_plugins)
                            touch_conversation(conv_id)
                            log.info(f"[Chat submit] DB saved task_id={chat_task_id} len={len(_final_text)}")
                        except Exception as _de:
                            log.warning(f"[Chat submit] DB save failed: {_de}")
                elif not is_task_recalled(chat_task_id):
                    log.warning(
                        f"[Chat submit] empty final text task_id={chat_task_id} conv={conv_id} "
                        f"repo={repo_key} detail={(_ctm_error_detail or '(no engine detail)')[:300]}")
                    try:
                        add_message(conv_id, "agent", "（无返回内容）",
                                    task_id=chat_task_id, generate_status=3, plugins=_plugins)
                        touch_conversation(conv_id)
                    except Exception as _de:
                        log.warning(f"[Chat submit] DB save (empty) failed: {_de}")
                _mu.finish(session_id=_new_sid)
                if _final_text and not is_task_recalled(chat_task_id):
                    try:
                        import asyncio as _aio
                        _dispatch_push_to_main_loop(_push_reply_to_feishu(conv, user, _final_text))
                    except Exception:
                        pass
                if _new_sid and not runtime_session_id:
                    try:
                        update_conversation(conv_id, runtime_session_id=_new_sid)
                    except Exception:
                        pass

        ChatTaskManager.submit(chat_task_id, conv_id, user["id"], user["username"], agent_fn)
    else:
        from src.domains.runtime.engine.service import enqueue_task
        from src.api.session_store import get_or_create_agent_session
        session = get_or_create_agent_session(f"chat:{user['id']}", "chat", backend_name, runtime_id=rid)
        enqueue_tid = enqueue_task(
            agent_session_id=session.get("id") or "",
            runtime_id=rid,
            event_seq=None, issue_id="",
            repo_key=repo_key or f"chat:{user['id']}", agent_type="chat",
            skill=skill_name or "chat",
            skill_id=skill_id,
            prompt=prompt, cwd=cwd,
            runtime_session_id=runtime_session_id,
            event_type="chat",
            account=user.get("username") or "", user_id=user["id"],
            repo_gitcode_token="",
            env_extra={**chat_session_env_extra(
                          user["id"], conv_id, repo_key, runtime_id=rid,
                          issue_number=(conv or {}).get("issue_number") or ""),
                       **resolve_task_server_env(rid)},
        )
        log.info(f"Chat submit enqueued: enqueue_tid={enqueue_tid} chat_task_id={chat_task_id}")
        _CHAT_ENQUEUE_MAP[chat_task_id] = enqueue_tid

        def remote_agent_fn():
            """轮询远端 task_messages → yield 事件"""
            import time as _t
            from src.domains.runtime.engine.service import get_task
            _final_text = ""
            last_seq = 0
            while True:
                _t.sleep(0.5)
                if is_task_recalled(chat_task_id):
                    try:
                        from src.domains.runtime.engine.service import cancel_task as _svc_cancel_task
                        _svc_cancel_task(enqueue_tid)
                        log.info(f"[Chat submit remote] task recalled, cancelled remote task "
                                 f"enqueue_tid={enqueue_tid} chat_task_id={chat_task_id}")
                    except Exception as _rce:
                        log.warning(f"[Chat submit remote] cancel recalled task failed: {_rce}")
                    break
                tk = get_task(enqueue_tid)
                if tk and tk.get("status") in ("completed", "failed", "cancelled"):
                    _final_text = tk.get("result_text") or ""
                    if not _final_text and tk.get("status") == "completed":
                        _final_text = _EMPTY_RESULT_TEXT
                    elif tk.get("status") == "failed":
                        _final_text = _format_chat_failure_text(enqueue_tid)
                    break
            if is_task_recalled(chat_task_id):
                log.info(f"[Chat submit remote] task recalled, skip DB save task_id={chat_task_id}")
                return
            try:
                add_message(conv_id, "agent", _final_text,
                           task_id=chat_task_id, generate_status=2, plugins=_plugins)
                touch_conversation(conv_id)
            except Exception as _de:
                log.warning(f"[Chat submit remote] DB save failed: {_de}")
            try:
                import asyncio as _aio
                _dispatch_push_to_main_loop(_push_reply_to_feishu(conv, user, _final_text))
            except Exception:
                pass
            yield ("done", {"text": _final_text})

        ChatTaskManager.submit(chat_task_id, conv_id, user["id"], user["username"], remote_agent_fn)

    return {"task_id": chat_task_id, "conversation_id": conv_id, "status": "running",
            "message_id": message_id, "plugins": _plugins,
            "plugin_warnings": _plugin_warnings}

@router.get("/task/{task_id}/stream", operation_id="chat_task_stream", summary="Async task stream", description="SSE subscribe to task output: replays the buffer then appends live events; DB fallback for finished tasks.")
async def chat_task_stream(task_id: str, user: dict = Depends(require_no_session_token)):
    """SSE 订阅任务输出 — 先重放缓冲，再实时追加（学习 Admin AI subscribe）。

    - 内存有任务 → 重放 events 缓冲 + 加入 subscribers 接收后续
    - 内存无任务 → 查 DB 获取最终结果（已完成/跨机器）
    """
    from src.api.chat_task_manager import ChatTaskManager

    loop = asyncio.get_running_loop()
    q, task = ChatTaskManager.subscribe(task_id, loop)

    if not q:
        from src.kernel.config import get_chat_stream_timeout, CHAT_STREAM_HEARTBEAT_INTERVAL as _hb_interval

        async def _poll_db_stream():
            import time as _t
            conv_id = ""
            timeout_s = get_chat_stream_timeout()
            yield f"data: {json.dumps({'type': '思考中', 'text': ''})}\n\n"
            deadline = _t.time() + timeout_s
            last_heartbeat = _t.time()
            while _t.time() < deadline:
                try:
                    rows = [r for r in _rt.read_all_any("messages_by_task", (task_id,))]
                except Exception as _e:  # noqa: BLE001 - 兜底查询失败按「暂无消息」继续轮询
                    log.debug(f"chat stream db poll failed: {_e}")
                    rows = []
                if not rows:
                    yield f"data: {json.dumps({'type': 'error', 'text': '任务不存在', 'task_id': task_id})}\n\n"
                    return
                has_agent = any(r[1] == "agent" for r in rows)
                if has_agent:
                    for r in rows:
                        if r[1] == "agent":
                            content = r[3] or ""
                            conv_id = r[4] or ""
                            gen_status = r[2]
                            evt_type = "done" if gen_status == 2 else "error"
                            yield f"data: {json.dumps({'type': evt_type, 'text': content, 'conversation_id': conv_id, 'task_id': task_id})}\n\n"
                            return
                conv_id = rows[0][4] if rows else ""
                if _t.time() - last_heartbeat >= _hb_interval:
                    yield f"data: {json.dumps({'type': '思考中', 'text': '仍在处理，请稍候…'})}\n\n"
                    last_heartbeat = _t.time()
                await asyncio.sleep(1)
            yield f"data: {json.dumps({'type': 'error', 'text': f'查询超时（{timeout_s}s），请重试', 'conversation_id': conv_id, 'task_id': task_id})}\n\n"

        return StreamingResponse(
            _poll_db_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive",
                     "X-Accel-Buffering": "no"},
        )

    async def event_stream():
        import time as _t
        from src.kernel.config import get_chat_stream_timeout, CHAT_STREAM_HEARTBEAT_INTERVAL as _hb_interval
        timeout_s = get_chat_stream_timeout()
        deadline = _t.time() + timeout_s
        if not task.events:
            yield f"data: {json.dumps({'type': '思考中', 'text': ''})}\n\n"
        while True:
            remaining = deadline - _t.time()
            if remaining <= 0:
                yield f"data: {json.dumps({'type': 'error', 'text': f'超时（{timeout_s}s 无输出）'})}\n\n"
                ChatTaskManager.unsubscribe(task_id, q)
                return
            try:
                item = await asyncio.wait_for(q.get(), timeout=max(min(_hb_interval, remaining), 0.1))
            except asyncio.TimeoutError:
                yield f"data: {json.dumps({'type': '思考中', 'text': '仍在处理，请稍候…'})}\n\n"
                continue
            if item is None:
                break
            yield f"data: {item}\n\n"
        final_text = task.final_text if task else ""
        yield f"data: {json.dumps({'type': 'done', 'text': final_text, 'task_id': task_id})}\n\n"
        ChatTaskManager.unsubscribe(task_id, q)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive",
                 "X-Accel-Buffering": "no"},
    )

import threading as _threading

_chat_tasks: dict = {}

_chat_tasks_lock = _threading.Lock()

_CHAT_TASK_TTL = 30 * 60


@router.post("/send/async", operation_id="chat_send_async", summary="Send message (async)", description="Async message send: DB/engine work runs in executors. Local engines return a fallback stream; remote engines return task_id.")
async def send_message_async(body: ChatMessage, user: dict = Depends(require_no_session_token)):
    """异步发送消息：所有同步 DB/引擎操作在 run_in_executor 中执行，不阻塞 event loop。

    本机直连 → 返回 fallback_stream（前端回退到 send/stream）
    远端引擎 → 返回 task_id（前端轮询 status）
    """
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, _sync_send_async, body, user)
    if result.get("_enqueue_task_id"):
        asyncio.ensure_future(_poll_worker(result["task_id"], result["_enqueue_task_id"],
                                           result["conversation_id"], result.get("plugins") or []))
    result.pop("_enqueue_task_id", None)
    return result

def _sync_send_async(body: ChatMessage, user: dict) -> dict:
    """send/async 的同步实现（在线程池中执行，不阻塞 event loop）。"""
    import time as _t, uuid as _uuid
    conv_id = body.conversation_id
    if conv_id:
        conv = get_conversation(conv_id)
        if not conv or str(conv["user_id"]) != str(user["id"]):
            raise HTTPException(status_code=404, detail={"code": 404, "message": "对话不存在"})
    else:
        conv_id = create_conversation(user["id"], body.repo_key)
    conv = get_conversation(conv_id)
    _auto_title(conv, body.message)

    import uuid as _uuid
    chat_task_id = "chat_" + _uuid.uuid4().hex[:12]
    add_message(conv_id, "user", body.message + _build_image_markers(_save_chat_images(body.image_data, conv_id)) + _build_file_markers(_save_chat_files(body.file_data, conv_id)), task_id=chat_task_id, generate_status=1)
    mark_task_processing_by_conversation(conv_id)

    cfg = _get_chat_config(user["id"])
    backend_name = cfg.get("backend", "")
    skill_name = cfg.get("skill", "") or "chat"
    skill_id = cfg.get("skill_id", 0) or 0
    acc = _get_acc(user["username"]) or {}
    history = get_messages(conv_id, limit=20)
    repo_key = conv.get("repo_key", "") if conv else body.repo_key
    from src.api.deps import get_user_token_for_repo
    user_token = get_user_token_for_repo(repo_key, user["username"], user_id=user["id"])
    gitcode_token = _resolve_gitcode_token(user_token, repo_key)

    _plugins = _resolve_effective_plugins(body.plugins, cfg)
    _validate_plugins(_plugins, repo_key)

    prompt, runtime_session_id = _build_chat_prompt_for(cfg, user, acc, history, repo_key, conv, body.message,
                                                        skill_name, skill_id, backend_name=backend_name,
                                                        plugins=_plugins)

    if body.image_data:
        prompt += "\n\n" + _understand_image(body.image_data)

    if body.file_data:
        prompt += "\n\n" + _understand_files(body.file_data)

    if body.video_data:
        prompt += "\n\n" + _understand_video(body.video_data)

    rid = cfg.get("runtime_id") or 0
    if not rid:
        try:
            from src.domains.runtime.engine.engine_select import resolve_chat_engine
            rid = resolve_chat_engine(user.get("id") or 0, user.get("username") or "",
                                       repo_key, "chat") or 0
        except Exception:
            rid = 0

    from src.domains.runtime.engine.service import runtime_execution_kind, EXEC_MODE_DIRECT, runtime_credential_id
    kind = runtime_execution_kind(rid)
    if kind != EXEC_MODE_DIRECT and (runtime_credential_id(rid) or 0) == 0 and backend_name:
        from src.kernel.session_manager import _resolve_chat_runtime_id
        rid = _resolve_chat_runtime_id(backend_name) or 0
        kind = runtime_execution_kind(rid)

    if kind == EXEC_MODE_DIRECT:
        return {"task_id": "", "conversation_id": conv_id, "status": "fallback_stream",
                "_enqueue_task_id": ""}

    task_id = "chat_" + _uuid.uuid4().hex[:12]
    try:
        from src.domains.runtime.engine.service import enqueue_task
        from src.api.session_store import get_or_create_agent_session
        session = get_or_create_agent_session(f"chat:{user['id']}", "chat", backend_name, runtime_id=rid)
        tid = enqueue_task(
            agent_session_id=session.get("id") or "",
            runtime_id=rid,
            event_seq=None, issue_id="",
            repo_key=repo_key or f"chat:{user['id']}", agent_type="chat",
            skill=skill_name or "chat",
            skill_id=skill_id,
            prompt=prompt, cwd=_get_chat_cwd(user["id"], repo_key, conv_id),
            runtime_session_id=runtime_session_id,
            event_type="chat",
            account=user.get("username") or "", user_id=user["id"],
            repo_gitcode_token="",
            env_extra={**chat_session_env_extra(
                          user["id"], conv_id, repo_key, runtime_id=rid,
                          issue_number=(conv or {}).get("issue_number") or ""),
                       **resolve_task_server_env(rid)},
        )
        with _chat_tasks_lock:
            _chat_tasks[task_id] = {
                "status": "running", "events": [], "result": "", "error": "",
                "conv_id": conv_id, "user_id": user["id"],
                "created_at": _t.time(), "finished_at": 0,
                "enqueue_task_id": tid,
            }
        return {"task_id": task_id, "conversation_id": conv_id, "status": "running",
                "_enqueue_task_id": tid, "plugins": _plugins}
    except Exception as e:
        return {"task_id": "", "conversation_id": conv_id, "status": "error", "message": str(e)[:200]}

async def _poll_worker(chat_task_id: str, enqueue_task_id: str, conv_id: str, plugins=None):
    """轻量级异步轮询：每 2s 查 worker 任务状态，完成时写入结果。"""
    _capture_chat_main_loop()
    import time as _t
    while True:
        await asyncio.sleep(2)
        from src.domains.runtime.engine.service import get_task
        tk = get_task(enqueue_task_id)
        if tk and tk.get("status") in ("completed", "failed", "cancelled"):
            final_text = tk.get("result_text") or ""
            if not final_text and tk.get("status") == "completed":
                final_text = _EMPTY_RESULT_TEXT
            elif tk.get("status") == "failed":
                final_text = _format_chat_failure_text(enqueue_task_id)
            add_message(conv_id, "agent", final_text, plugins=plugins)
            touch_conversation(conv_id)
            with _chat_tasks_lock:
                t = _chat_tasks.get(chat_task_id)
                if t:
                    t["status"] = "done"
                    t["result"] = final_text
                    t["finished_at"] = _t.time()
            break

def _execute_chat_task(task_id: str):
    """后台执行 chat 任务（direct 模式 stream_agent / queue 模式 enqueue + wait）。"""
    import asyncio as _aio
    with _chat_tasks_lock:
        task = _chat_tasks.get(task_id)
        if not task:
            return
        task["status"] = "running"

    try:
        backend_name = task.get("backend", "")
        rid = task.get("runtime_id", 0)
        prompt = task.get("prompt", "")
        conv_id = task.get("conv_id", "")
        conv = task.get("conv", {})
        user = task.get("user", {})
        skill_name = task.get("skill_name", "chat")
        skill_id = task.get("skill_id", 0)
        repo_key = task.get("repo_key", "")
        runtime_session_id = task.get("runtime_session_id", "")
        cwd = task.get("cwd", "")
        plugins = task.get("plugins") or []

        from src.domains.runtime.engine.service import runtime_execution_kind, EXEC_MODE_DIRECT
        kind = runtime_execution_kind(rid)
        _exec_error = ""

        if kind == EXEC_MODE_DIRECT:
            from src.domains.runtime.engine.executor import stream_agent
            final_text = ""
            try:
                for evt_type, data in stream_agent(
                    rid, prompt, cwd=cwd,
                    skill=skill_name, skill_id=skill_id,
                    runtime_session_id=runtime_session_id,
                    repo_gitcode_token="",
                    repo_key=repo_key,
                ):
                    if evt_type == "text" or evt_type == "token":
                        text = data if isinstance(data, str) else str(data)
                        final_text += text
                        with _chat_tasks_lock:
                            t = _chat_tasks.get(task_id)
                            if t:
                                t["events"].append({"type": "token", "data": text})
                                t["result"] = final_text
                    elif evt_type == "done" or evt_type == "complete":
                        if isinstance(data, dict):
                            _exec_errors = data.get("errors") or []
                            _exec_stderr = data.get("stderr") or ""
                            if _exec_errors:
                                _exec_error = " ".join(str(e) for e in _exec_errors) + " " + str(_exec_stderr)
                            elif _exec_stderr:
                                _exec_error = str(_exec_stderr)
                        if data:
                            final_text = data if isinstance(data, str) else (data.get("text", "") if isinstance(data, dict) else str(data))
                        break
                    elif evt_type == "error":
                        _exec_error = str(data)[:500]
                        with _chat_tasks_lock:
                            t = _chat_tasks.get(task_id)
                            if t:
                                t["error"] = str(data)[:500]
                        break
            except Exception as e:
                final_text = f"查询异常: {e}"
                with _chat_tasks_lock:
                    t = _chat_tasks.get(task_id)
                    if t:
                        t["error"] = str(e)[:500]
        else:
            from src.domains.runtime.engine.service import enqueue_task
            from src.api.session_store import get_or_create_agent_session
            session = get_or_create_agent_session(f"chat:{user.get('id', 0)}", "chat", backend_name, runtime_id=rid)
            tid = enqueue_task(
                agent_session_id=session.get("id") or "",
                runtime_id=rid,
                event_seq=None, issue_id="",
                repo_key=repo_key or f"chat:{user.get('id', 0)}", agent_type="chat",
                skill=skill_name or "chat",
                skill_id=skill_id,
                prompt=prompt, cwd=cwd,
                runtime_session_id=runtime_session_id,
                event_type="chat",
                account=user.get("username") or "", user_id=user.get("id", 0),
                repo_gitcode_token="",
                env_extra={**chat_session_env_extra(
                              user.get("id", 0), conv_id, repo_key, runtime_id=rid,
                              issue_number=(conv or {}).get("issue_number") or ""),
                           **resolve_task_server_env(rid)},
            )
            import time as _t
            while True:
                from src.domains.runtime.engine.service import get_task
                tk = get_task(tid)
                if tk and tk.get("status") in ("completed", "failed", "cancelled"):
                    final_text = tk.get("result_text") or ""
                    if not final_text and tk.get("status") == "completed":
                        final_text = _EMPTY_RESULT_TEXT
                    elif tk.get("status") == "failed":
                        final_text = _format_chat_failure_text(tid)
                    break
                _t.sleep(1)

        if not final_text:
            final_text = f"收到您的消息：「{task.get('body_message', '')}」\n\n当前使用 {backend_name} 后端处理。"

        _task_repo_key = task.get("repo_key", "")
        if _task_repo_key and not _task_repo_key.startswith("chat:") and _exec_error:
            _err_lower = _exec_error.lower()
            _is_401 = is_auth_401_error(_err_lower)
            if _is_401:
                try:
                    from src.kernel.token_service import detect_and_mark_repo_token_expired
                    _task_error_code = detect_and_mark_repo_token_expired(_task_repo_key) or ""
                    if _task_error_code:
                        from src.domains.runtime.vcs.platform_card import display_name_for_repo_key as _dn
                        _pName = _dn(_task_repo_key)
                        final_text = f"⚠️ {_pName} Token 已过期或被撤销，请在设置页重新绑定 Token 后重试。"
                except Exception as _te:
                    from src.kernel.config import log as _cte_log
                    _cte_log.warning(f"Chat task post-exec 401 detect failed: {_te}")

        add_message(conv_id, "agent", final_text, plugins=plugins)
        touch_conversation(conv_id)
        try:
            _dispatch_push_to_main_loop(_push_reply_to_feishu(conv, user, final_text))
        except Exception:
            pass
        if runtime_session_id and not task.get("runtime_session_id"):
            update_conversation(conv_id, runtime_session_id=runtime_session_id)

        with _chat_tasks_lock:
            t = _chat_tasks.get(task_id)
            if t:
                t["status"] = "done"
                t["result"] = final_text
                t["finished_at"] = _t.time()
                t["events"].append({"type": "done", "data": final_text})
    except Exception as e:
        import time as _t
        with _chat_tasks_lock:
            t = _chat_tasks.get(task_id)
            if t:
                t["status"] = "error"
                t["error"] = str(e)[:500]
                t["finished_at"] = _t.time()
        from src.kernel.config import log
        log.warning(f"Chat task {task_id} failed: {e}")

@router.get("/task/{task_id}/status", operation_id="chat_task_status", summary="Async task status", description="Queries chat task status (cross-machine; memory -> legacy cache -> DB fallback).")
def chat_task_status(task_id: str, user: dict = Depends(require_no_session_token)):
    """查询 chat 任务状态（跨机器可查，对齐 Admin AI getTaskFinalStatus）。

    ChatTaskManager 内存优先（v2）→ 旧 _chat_tasks 内存 → DB 兜底。
    generate_status: 1=生成中(user已写) 2=成功(assistant已写) 3=失败 4=中断
    """
    import time as _t

    from src.api.chat_task_manager import ChatTaskManager
    mem = ChatTaskManager.get_status(task_id)
    if mem:
        return {
            "task_id": task_id,
            "status": mem["status"],
            "result": mem["text"],
            "text": mem["text"],
            "error": mem["error"],
            "source": "memory_v2",
        }

    with _chat_tasks_lock:
        task = _chat_tasks.get(task_id)
        if task:
            return {
                "task_id": task_id,
                "status": task["status"],
                "result": task.get("result", ""),
                "text": task.get("result", ""),
                "error": task.get("error", ""),
                "conversation_id": task.get("conv_id", ""),
                "elapsed_ms": int(_t.time() * 1000 - task.get("created_at", 0) * 1000),
                "source": "memory_v1",
            }

    try:
        rows = [tuple(r) for r in _rt.read_all_any("messages_by_task", (task_id,))]
    except Exception as _e:  # noqa: BLE001 - 取数失败降级为 not_found，不把 500 抛给前端
        log.warning(f"chat task status db fallback failed ({task_id}): {_e}")
        rows = []
    has_user = any(r[1] == "user" for r in rows)
    has_assistant = any(r[1] == "agent" for r in rows)
    if has_assistant:
        for r in rows:
            if r[1] == "agent":
                gen_status = r[2]
                content = r[3] or ""
                conv_id = r[4] or ""
                status = "done" if gen_status == 2 else "error"
                return {"task_id": task_id, "status": status, "result": content,
                        "text": content,
                        "conversation_id": conv_id, "error": "" if gen_status == 2 else "生成失败",
                        "source": "db"}
    if has_user and not has_assistant:
        conv_id = (rows[0][4] if rows and len(rows[0]) > 4 else "") or ""
        age = _turn_age_secs(rows[0][5] if rows and len(rows[0]) > 5 else "")
        _orphan_timeout = _orphan_timeout_secs()
        if age is not None and age > _orphan_timeout:
            log.info(f"chat task status: orphan turn {task_id} aged {int(age)}s "
                     f"→ error (no agent row)")
            return {"task_id": task_id, "status": "error", "result": "",
                    "text": "", "conversation_id": conv_id,
                    "error": f"任务已中断（超过 {int(_orphan_timeout // 60)} 分钟无回复记录）",
                    "source": "db"}
        return {"task_id": task_id, "status": "running", "result": "",
                "text": "",
                "conversation_id": conv_id, "error": "",
                "source": "db"}
    return {"task_id": task_id, "status": "not_found"}

import json, asyncio, hashlib, tempfile, os, threading, time

from src.api.chat_session_env import chat_session_env_extra

def _safe_im_app_ref(app_id: str, provider: str = "") -> str:
    """日志里的 IM app 标识：Slack 的 app_id 位存 Bot Token → 只输出不可逆摘要。

    非 Slack 渠道保持既有前缀；Slack 渠道或形如 xoxb-/xapp- 的值一律摘要，
    绝不把令牌片段写进日志。
    """
    value = str(app_id or "")
    prov = str(provider or "").strip().lower()
    if prov == "slack" or value.startswith(("xoxb-", "xapp-")):
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
        return f"slack:{digest}"
    if prov == "telegram" or _looks_like_telegram_token(value):
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
        return f"telegram:{digest}"
    if prov == "wechat":
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
        return f"wechat:{digest}"
    return value[:30]

def _looks_like_telegram_token(value: str) -> bool:
    """Telegram Bot Token 形态 `123456:ABC-DEF…` → 日志只留摘要，不落明文片段。"""
    head, sep, tail = str(value or "").partition(":")
    return bool(sep and head.isdigit() and len(tail) >= 10)

def _capture_chat_main_loop() -> None:
    """主循环入口（chat_submit 等 async handler）顺手记录主事件循环。

    后台线程（ChatTaskManager/_execute_chat_task）的飞书推送要投递回主 loop——
    共享 aiohttp ClientSession 绑定主 loop，跨 loop 直接 asyncio.run 会抛
    "Timeout context manager should be used inside a task"。
    """
    global _CHAT_MAIN_LOOP
    try:
        import asyncio
        loop = asyncio.get_running_loop()
        if _CHAT_MAIN_LOOP is not loop:
            _CHAT_MAIN_LOOP = loop
    except RuntimeError:
        pass

def _feishu_push_ctx(app_id: str, app_secret: str):
    """按 app_id 复用 BotContext（token 缓存挂在 ctx 上，避免每次推送重新换 token）。"""
    ctx = _feishu_push_ctx_cache.get(app_id)
    if ctx is None:
        from src.domains.runtime.im.feishu_async import BotContext
        ctx = BotContext(app_id=app_id, app_secret=app_secret, bot_type="chat_bot")
        _feishu_push_ctx_cache[app_id] = ctx
    return ctx

def _active_im_installation(user_id):
    """当前用户 active 的 IM 安装（A2 收尾后凭证真相源；无则 {}）。"""
    try:
        from src.domains.runtime.im.engine_wiring import get_active_installation
        return get_active_installation("user", owner_user_id=str(user_id)) or {}
    except Exception as e:
        log.warning(f"Chat IM: read installation failed: {e}")
        return {}

def _get_provider_installation(user_id, channel_type: str) -> dict:
    """按渠道取该用户 active 安装（多渠并存时按渠道隔离旧值，不能取"全局最近一条"）。"""
    try:
        from src.domains.runtime.im.engine_wiring import get_active_installation
        return get_active_installation("user", owner_user_id=str(user_id),
                                       channel_type=str(channel_type or "")) or {}
    except Exception as e:
        log.warning(f"Chat IM: read installation({channel_type}) failed: {e}")
        return {}

def _user_im_installations(user_id) -> dict:
    """该用户每个渠道最新一条可用安装（active/disabled）→ {channel_type: {status, config}}。

    前端多渠并存（如微信 + 企业微信同时启用）时，各渠道表单需要各自的凭证回显；
    只取"全局最近一条"会让其余渠道恒为空 → 误显示"未接入"。
    """
    out: dict = {}
    try:
        rows = mgmt_public.installation_user_channel_rows_any(str(user_id))
        for ctype, st, raw in rows or []:
            key = str(ctype or "").strip().lower()
            if not key or key in out:
                continue
            try:
                cfg = json.loads(raw or "{}")
            except Exception:
                cfg = {}
            out[key] = {"status": str(st or ""), "config": cfg if isinstance(cfg, dict) else {}}
    except Exception as e:
        log.warning(f"Chat IM: read user installations failed: {e}")
    return out

@router.post("/im/wechat/login/start", operation_id="chat_wechat_login_start",
             summary="Start WeChat ilink QR login",
             description="Requests an ilink bot QR code and returns login_id + qrcode_img_content; poll status until confirmed.")
async def chat_wechat_login_start(user: dict = Depends(require_no_session_token)):
    """取微信 ilink 绑定二维码（进程内状态机 TTL 10 分钟）。"""
    from src.domains.runtime.im.adapters.wechat.login import default_login_manager
    manager = default_login_manager()
    try:
        return await manager.start()
    except Exception as e:
        log.warning(f"Chat IM: wechat login start failed: {e}")
        raise HTTPException(status_code=502, detail={"code": 502, "message": "获取微信绑定二维码失败，请稍后重试"})

def _persist_wechat_login(user: dict, credentials: dict) -> bool:
    """confirmed 凭证落 `grape_t_channel_installation`（A2 收尾：不再回写 legacy im_* 三列）。"""
    bot_token = str(credentials.get("bot_token") or "")
    bot_id = str(credentials.get("ilink_bot_id") or "")
    if not bot_token or not bot_id:
        return False
    baseurl = str(credentials.get("baseurl") or "")
    ilink_user_id = str(credentials.get("ilink_user_id") or "")
    from datetime import datetime as _dt
    extra = {
        "bot_token": bot_token,
        "ilink_user_id": ilink_user_id,
        "bound_at": _dt.now().isoformat(),
    }
    if baseurl:
        extra["baseurl"] = baseurl
    try:
        from src.domains.runtime.im.engine_wiring import (
            supersede_prior_wechat_installs,
            sync_installation,
        )
        ok = sync_installation(
            "user", owner_user_id=str(user["id"]), app_id=bot_id,
            app_secret=bot_token, channel_type="wechat", extra_config=extra)
        if ok:
            try:
                supersede_prior_wechat_installs(str(user["id"]), bot_id, ilink_user_id)
            except Exception as _se:      # noqa: BLE001 - 收口失败不影响扫码落库
                log.warning(f"Chat IM: wechat supersede prior installs failed: {_se}")
        if not ok:
            log.warning("Chat IM: wechat login installation write returned false")
            return False
    except Exception as e:
        log.warning(f"Chat IM: wechat login installation write failed: {e}")
        return False
    log.info(f"Chat IM: wechat bound app_id={_safe_im_app_ref(bot_id, 'wechat')} user={user['id']}")
    try:
        from src.domains.mgmt.public import log_audit as auth_audit
        auth_audit(
            "im_installation_change",
            user_id=int(user["id"]), operator_id=int(user["id"]),
            detail={"action": "wechat_qr_bind", "provider": "wechat",
                    "app_ref": _safe_im_app_ref(bot_id, "wechat"), "scope": "user"},
        )
    except Exception as _ae:
        log.warning(f"Chat IM: wechat bind audit failed: {_ae}")
    return True

@router.get("/im/wechat/login/status", operation_id="chat_wechat_login_status",
            summary="Get WeChat ilink login status",
            description="Short-poll proxy for ilink qrcode status: wait|scaned|need_verifycode|confirmed|expired. On confirmed the credential is stored to grape_t_channel_installation.")
async def chat_wechat_login_status(id: str = Query(""), verify_code: str = Query(""),
                                   user: dict = Depends(require_no_session_token)):
    """扫码状态短轮询；`need_verifycode` 时前端提交 PIN（verify_code 透传）。"""
    from src.domains.runtime.im.adapters.wechat.login import default_login_manager
    manager = default_login_manager()
    session = manager.get(id)
    if session is None:
        return {"status": "expired", "message": "登录会话不存在或已过期"}
    try:
        result = await manager.status(id, verify_code=verify_code)
    except Exception as e:
        log.warning(f"Chat IM: wechat login status failed: {e}")
        raise HTTPException(status_code=502, detail={"code": 502, "message": "查询扫码状态失败，请稍后重试"})
    credentials = result.pop("credentials", None)
    if result.get("status") == "confirmed" and isinstance(credentials, dict):
        if not credentials.get("_bound"):
            if _persist_wechat_login(user, credentials):
                credentials["_bound"] = True
    result.pop("_bound", None)
    return result

_IM_PROVIDERS = ("feishu", "dingtalk", "wecom", "slack", "telegram", "wechat")

_CHAT_MAIN_LOOP = None

_feishu_push_ctx_cache: dict = {}
